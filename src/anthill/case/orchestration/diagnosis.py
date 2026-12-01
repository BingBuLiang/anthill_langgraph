"""Case-side authority and persistence for the diagnosis supervisor's tools."""

from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from ipaddress import ip_address
from json import dumps, loads
from sqlite3 import Error as SQLiteError
from time import monotonic
from typing import TYPE_CHECKING, Literal, cast
from uuid import uuid4

from pydantic import JsonValue, TypeAdapter, ValidationError

from anthill.case.budget import BudgetLedger
from anthill.case.context_pack import aggregate_hypothesis_lineage, build_context_pack
from anthill.case.diagnosis_trace import DiagnosisTrace
from anthill.case.discovery import DiscoveryPass
from anthill.case.epistemic_history import EpistemicCommit, KnowledgeProjection
from anthill.case.evidence_access import ACCESS_LIMITS, EvidenceAccess
from anthill.case.inventory import AttestedInventory
from anthill.case.orchestration.assessment_projection import (
    AssessmentContext,
)
from anthill.case.orchestration.decision_admission import (
    admit_conclusion,
    evidence_version,
)
from anthill.case.orchestration.diagnosis_read import (
    AdmittedDiagnosisRead,
    DiagnosisReadAlreadyObserved,
    admit_cli_read,
    admit_diagnosis_read,
    diagnosis_read_key,
    reusable_read_feedback,
)
from anthill.case.orchestration.dynamic_scoping import (
    SCOPING_ROLE,
    SCOPING_SECONDS,
    InitialScopingLimits,
    build_scoping_result,
    derive_path_goal,
    investigate_structure,
    scoping_goal_key,
    validate_scoping_goal,
)
from anthill.case.orchestration.epistemic_state import (
    EpistemicState,
    HypothesisSnapshot,
    project_hypothesis_basis,
)
from anthill.case.orchestration.explanation_graph import (
    build_decision_input,
    build_explanation_graph,
    build_reasoning_state,
    decisive_finding_ids,
    reasoning_state_projection,
)
from anthill.case.orchestration.verification_admission import stable_claim_id
from anthill.case.orchestration.verification_host import (
    CAPABILITY_GAP_CODES,
    VerificationHost,
)
from anthill.case.policies.fault_targets import (
    ensure_hypothesis_fault_targets,
    excluded_fault_targets_named,
)
from anthill.case.policies.permissions import ReadPermissionPolicy
from anthill.case.presentation import render_diagnosis_result, render_diagnosis_stop
from anthill.case.scoping import revise_scope
from anthill.case.sqlite_store import DomainTransaction
from anthill.contracts.addressing import RoutePrefix
from anthill.contracts.case import CaseRecord, SymptomType, TaskContract
from anthill.contracts.claims import AtomicClaim, ObjectRef
from anthill.contracts.commands import CaseRunResult
from anthill.contracts.context import CaseContext
from anthill.contracts.context_pack import (
    ContextEpochs,
    ContextPack,
    ContextPackFocus,
    CriticalUnknownStateSummary,
    EpistemicStateSummary,
    EpochMatch,
    FindingSummary,
    HypothesisLineage,
    HypothesisStateSummary,
    QuestionActionLink,
    QuestionInvestigationResult,
    ReadFeedback,
)
from anthill.contracts.diagnosis import (
    CliReadProposal,
    DiagnosisReadProposal,
    DiagnosisResult,
    SkillLoadProposal,
)
from anthill.contracts.enums import (
    AssertionPolarity,
    BudgetResource,
    CaseStatus,
    CoverageCompleteness,
    DiagnosisDecision,
    EvidenceOrigin,
    EvidenceReadStatus,
    ObjectType,
    ObservationStatus,
    PredicateName,
    TruthValue,
)
from anthill.contracts.errors import (
    BudgetExceeded,
    CliCommandDenied,
    ContractViolation,
    PermissionDenied,
    UnsupportedCapability,
)
from anthill.contracts.evidence import EvidenceRecord
from anthill.contracts.evidence_access import (
    EvidenceAction,
    SearchEvidenceAction,
)
from anthill.contracts.explanation import DiagnosisDecisionInput, ExplanationGraphSummary
from anthill.contracts.findings import VerificationFinding
from anthill.contracts.goals import (
    AssessmentPremise,
    AssessmentRecord,
    GoalAssessment,
    GoalResolutionStatus,
    LoadSkillAction,
    ReadCliAction,
    ReadNetworkAction,
    VerificationAssignment,
    VerificationGoal,
    VerificationGoalProposal,
    VerificationReferenceIssue,
    VerificationReport,
)
from anthill.contracts.network import READ_CLI, ReadRequest
from anthill.contracts.observations import ObservationRecord
from anthill.contracts.paths import PathGoal, PathResult
from anthill.contracts.scopes import InvestigationScope, InvestigationTarget, ScopeExpansionRequest
from anthill.contracts.scoping import (
    RelationApplicability,
    ScopingFindings,
    ScopingGoal,
    ScopingResult,
    result_candidates,
)
from anthill.diagnosis.agents.structured import StructuredModel
from anthill.diagnosis.general_diagnosis.supervisor import (
    AbstainAction,
    ConcludeAction,
    DelegateScopingAction,
    DiagnosisProposal,
    DiagnosisTurn,
    GeneralDiagnosisAgent,
    Hypothesis,
    HypothesisAdmissionIssue,
    InspectEvidenceDiagnosisAction,
    LoadSkillDiagnosisAction,
    ReadCliDiagnosisAction,
    ReadNetworkDiagnosisAction,
    ReviseScopeAction,
    ScopingProposal,
    VerifyFormalAction,
    VerifyOpenAction,
    hypothesis_basis_sets,
    invalid_hypothesis_basis,
)
from anthill.diagnosis.hypothesis_verification import HypothesisVerificationAgent
from anthill.diagnosis.hypothesis_verification.planner import ModelVerificationPlanner
from anthill.diagnosis.hypothesis_verification.tool import (
    VerificationCall,
    VerificationWork,
    VerifyHypothesisTool,
)
from anthill.diagnosis.scoping.agent import ModelScopingAgent
from anthill.evidence.coverage import observed_absence_domain
from anthill.evidence.interpreter import ObservationInterpreter
from anthill.evidence.ledger import InMemoryEvidenceLedger, supersede_stale_evidence
from anthill.evidence.observations import InMemoryObservationStore
from anthill.knowledge.skills import DEFAULT_SKILL_REGISTRY, SkillRegistry, SkillSessionState
from anthill.network.capabilities import (
    READ_BGP_PEER,
    READ_BGP_ROUTE,
    READ_DEVICE_CONFIG,
    READ_IP_ROUTE,
    CapabilityRegistry,
)
from anthill.network.context import NetworkContextView, register_relations
from anthill.network.derivation import relations_from_observation_evidence
from anthill.network.gateway import GatekeepingReadGateway
from anthill.network.path_reconstruction import reconstruct_path
from anthill.network.relation_projection import RelationProjection, project_relations
from anthill.verification.predicates import build_first_registry

if TYPE_CHECKING:
    from anthill.case.application import _Assembly

MAX_NO_PROGRESS = 3
TERMINAL_TRUTHS = frozenset({TruthValue.TRUE, TruthValue.FALSE})
_ROUTE_PREFIX = TypeAdapter(RoutePrefix)
_BGP_VERIFICATION_SELECTORS = {
    READ_BGP_ROUTE: ("vrf", "afi_safi", "table", "prefix"),
    READ_IP_ROUTE: ("vrf", "afi_safi", "table", "prefix"),
    READ_BGP_PEER: ("vrf", "afi_safi", "peer"),
}
VERIFICATION_OPERATIONS = frozenset(
    operation for spec in build_first_registry().specifications
    for operation in spec.acquisition_operations
)
# 「能力缺口」判据只有一处定义（`verification_host.CAPABILITY_GAP_CODES`，本模块
# 第 45 行直接导入）：义务状态机用它决定 BLOCKED，协调层用它决定计入 `no_progress`。
# 两边共用同一集合，避免"同一原因在投影里算缺口、在闸门里算证据不足"
# （审计 R-01 / R-02：判据必须单点）。


@dataclass(frozen=True)
class _AdmissionVerdict:
    r"""L4 假设准入的拒绝裁决：`feedback` 是模型下一轮可见的反馈。

    - 普通准入错误：`feedback` 保持原有字符串格式（兼容历史契约）；
    - 归因约束（`EXCLUDED_FAULT_TARGET`）：`feedback` 是结构化的
      `HypothesisAdmissionIssue`，并额外携带被拒对象与约束，供
      `DiagnosisTrace` 完整落盘。
    """

    reason: str
    feedback: JsonValue
    rejected_hypothesis_refs: tuple[str, ...] = ()
    rejected_fault_targets: tuple[str, ...] = ()
    constraints: tuple[str, ...] = ()


def _complete_stdout_digest(observation: ObservationRecord) -> str | None:
    if (
        observation.raw_archive_status != "AVAILABLE"
        or observation.status is not ObservationStatus.SUCCEEDED
        or observation.truncated
    ):
        return None
    return next(
        (ref.digest for ref in observation.raw_output_refs
         if ref.stream == "stdout" and ref.capture_complete and ref.captured_bytes),
        None,
    )


def _sorted_json_list(values: Iterable[str]) -> list[JsonValue]:
    return [value for value in sorted(values)]


def _cli_admission_issue(exc: Exception) -> dict[str, JsonValue] | None:
    """Expose Host-owned CTBench command choices without weakening the gateway policy."""
    if not isinstance(exc, CliCommandDenied):
        return None
    return {
        "stage": "HOST_ADMISSION",
        "code": exc.code,
        "reason": exc.reason,
        "device": exc.device,
        "allowed_commands": list(exc.allowed_commands),
    }


def _bind_interpretation_evidence_refs(
    turn: DiagnosisTurn, context: ContextPack, model_context: ContextPack,
    access: EvidenceAccess | None,
) -> DiagnosisTurn:
    def visible(pack: ContextPack) -> set[str]:
        return {row.evidence_id for row in pack.evidence_summary
                if row.active and row.epoch_match is not EpochMatch.MISMATCH}

    eligible = visible(context) & visible(model_context)
    interpretations = []
    for item in turn.candidate_interpretations:
        misplaced = tuple(ref for ref in item.span_refs
                          if ref in eligible and (access is None or not access.has_span(ref)))
        evidence = tuple(dict.fromkeys((*item.evidence_refs, *misplaced)))
        if not misplaced or len(evidence) > 12:
            interpretations.append(item)
            continue
        interpretations.append(item.model_copy(update={
            "evidence_refs": evidence,
            "span_refs": tuple(ref for ref in item.span_refs if ref not in misplaced),
        }))
    return turn.model_copy(update={"candidate_interpretations": tuple(interpretations)})


def _span_reference_verdict(
    turn: DiagnosisTurn, context: ContextPack, access: EvidenceAccess | None,
    model_context: ContextPack | None = None,
) -> _AdmissionVerdict | None:
    """Report rejected fields using only evidence visible in the model snapshot."""
    fields = [
        (f"{name}[{index}].span_refs", item.ref, item.span_refs)
        for name in ("hypotheses", "candidate_interpretations")
        for index, item in enumerate(getattr(turn, name))
    ]
    if turn.verify_call is not None:
        fields.append(("verify_call.goal.span_refs", None, turn.verify_call.goal.span_refs))
    model_pack = model_context if model_context is not None else context
    model_evidence = {row.evidence_id: row for row in model_pack.evidence_summary}
    current_evidence = {row.evidence_id: row for row in context.evidence_summary}
    fields_with_errors: list[dict[str, JsonValue]] = []
    for field_path, owner_ref, refs in fields:
        invalid = {ref for ref in refs if access is None or not access.has_span(ref)}
        if invalid:
            known_evidence = invalid & model_evidence.keys()
            current = {
                ref for ref in known_evidence
                if (row := current_evidence.get(ref)) is not None
                and row.active and row.epoch_match is not EpochMatch.MISMATCH
                and model_evidence[ref].active
                and model_evidence[ref].epoch_match is not EpochMatch.MISMATCH
            }
            stale = {
                ref for ref in known_evidence
                if not model_evidence[ref].active
                or model_evidence[ref].epoch_match is EpochMatch.MISMATCH
                or ((row := current_evidence.get(ref)) is not None and (
                    not row.active or row.epoch_match is EpochMatch.MISMATCH
                ))
            }
            fields_with_errors.append({
                "field_path": field_path, "owner_ref": owner_ref,
                "invalid_refs": _sorted_json_list(invalid),
                "misplaced_evidence_refs": _sorted_json_list(current),
                "stale_evidence_refs": _sorted_json_list(stale),
            })
    if fields_with_errors:
        reason = "INVALID_SPAN_REFERENCE"
        first = fields_with_errors[0]
        model_spans = {row.span_id for row in model_pack.retained_spans}
        return _AdmissionVerdict(reason=reason, feedback={
            "stage": "HOST_ADMISSION", "code": reason, **first,
            "invalid_fields": fields_with_errors,
            "responsibility": "HOST" if access is None else "REFERENCE_ADMISSION",
            "reference_status": "ACCESS_UNAVAILABLE" if access is None else "NOT_ACCESSIBLE",
            "retryable": access is not None,
            "available_span_refs": _sorted_json_list(
                row.span_id for row in context.retained_spans
                if row.span_id in model_spans and access is not None and access.has_span(row.span_id)
            ),
            "allowed_corrections": [] if access is None else [
                "Use retained raw span IDs in span_refs. For structured Evidence IDs, "
                "use the owning object's evidence_refs where supported; otherwise omit "
                "the reference or obtain a retained span through evidence access."
            ],
            "reason": (
                "Evidence access is unavailable to the host."
                if access is None else
                "Span IDs must refer to accessible committed raw evidence spans."
            ),
            "committed": False,
        })
    return None


class _HypothesisUpdateViolation(ContractViolation):
    def __init__(self, code: str, index: int, ref: str, field: str, reason: str, **details: JsonValue):
        super().__init__(f"{code}: {ref}. {reason}")
        self.feedback = {
            "code": code, "field_path": f"hypotheses[{index}].{field}",
            "hypothesis_ref": ref, **details,
        }


def _bind_hypothesis_updates(
    proposal: DiagnosisProposal,
    previous: Mapping[str, HypothesisSnapshot],
    context: ContextPack,
    delivered_findings: Collection[str] | None = None,
    *, claim_material: Mapping[str, tuple[str, ...]] | None = None,
    delivered_claims: Collection[str] = (),
) -> DiagnosisTurn:
    """Apply only explicit candidate edits, and retire inherited stale references."""
    visible_findings, available_basis, visible_evidence = hypothesis_basis_sets(
        context, delivered_findings,
    )
    _, _, current_evidence = hypothesis_basis_sets(context, None)
    claim_material = claim_material or {}
    terminal = {
        row.finding.finding_id for row in context.finding_summary
        if row.finding.assertion_truth in TERMINAL_TRUTHS
    }
    visible_spans = {
        row.span_id for row in context.retained_spans
        if delivered_findings is None or row.span_id in delivered_findings
    }
    current_spans = {row.span_id for row in context.retained_spans}
    unavailable = {
        row.ref: set(row.unavailable_assessment_basis) for row in
        getattr(context.epistemic_state, "hypotheses", ())
    }
    hypotheses = []
    for index, update in enumerate(proposal.hypotheses):
        prior = previous.get(update.ref)
        data = {
            field: getattr(prior, field)
            for field in Hypothesis.model_fields
            if prior is not None and hasattr(prior, field)
        }
        for field in ("ref", "mechanism", "rationale", "investigation_priority", "fault_targets"):
            if field in update.model_fields_set:
                data[field] = getattr(update, field)
        if not data.get("mechanism") or not data.get("rationale"):
            missing = [field for field in ("mechanism", "rationale") if not data.get(field)]
            raise _HypothesisUpdateViolation(
                "HYPOTHESIS_DESCRIPTION_REQUIRED", index, update.ref, missing[0],
                f"Supply {', '.join(missing)} for this hypothesis.",
                hypothesis_exists=prior is not None, missing_fields=missing,
            )
        if prior is not None and (
            " ".join(data.get("mechanism", "").split()) != " ".join(prior.mechanism.split())
            or set(data.get("fault_targets", ())) != set(prior.fault_targets)
        ):
            # Evidence belongs to the old hypothesis meaning, not just its stable ref.
            # Explicit supports/conflicts below may bind current evidence again.
            for field in (
                "finding_refs", "supported_findings", "conflicting_findings",
                "evidence_refs", "span_refs", "knowledge_refs", "interpretation_refs",
                "supports", "conflicts",
            ):
                data[field] = ()
            data["evidence_assessment"] = None
        lost_basis = False
        for field, available in (
            ("finding_refs", visible_findings), ("supported_findings", visible_findings),
            ("conflicting_findings", visible_findings), ("evidence_refs", current_evidence),
            ("span_refs", current_spans),
        ):
            original = data.get(field, ())
            data[field] = tuple(
                ref for ref in original if ref in available and ref not in unavailable.get(update.ref, ())
            )
            lost_basis |= len(data[field]) != len(original)
        current_basis = (visible_findings | current_evidence | current_spans | claim_material.keys()) - unavailable.get(update.ref, set())
        for field, target in (("supports", "supported_findings"), ("conflicts", "conflicting_findings")):
            bindings = [
                item.model_copy(update={"basis_ids": tuple(ref for ref in item.basis_ids if ref in current_basis)})
                for item in data.get(field, ())
            ]
            lost_basis |= any(
                before.basis_ids != after.basis_ids
                for before, after in zip(data.get(field, ()), bindings, strict=True)
            )
            for item in getattr(update, field):
                refs = []
                for ref in item.basis_ids:
                    if ref.startswith("obs:"):
                        candidates = sorted(
                            row.evidence_id for row in context.evidence_summary
                            if row.observation_id == ref and row.evidence_id in visible_evidence
                        )
                        if len(candidates) > 1:
                            raise _HypothesisUpdateViolation(
                                "AMBIGUOUS_HYPOTHESIS_BASIS", index, update.ref, field,
                                "Cite a specific delivered Evidence record for this observation.",
                                invalid_refs=[ref], available_evidence_refs=candidates[:8],
                            )
                        if candidates:
                            ref = candidates[0]
                    refs.append(ref)
                invalid = invalid_hypothesis_basis(
                    refs, visible_findings, available_basis, visible_evidence,
                ) - visible_spans - (claim_material.keys() & set(delivered_claims))
                if invalid:
                    raise _HypothesisUpdateViolation(
                        "INVALID_HYPOTHESIS_BASIS", index, update.ref, f"{field}.basis_ids",
                        "Cite delivered current Evidence, Findings, spans with content, or grounded Claim refs from the reasoning graph.",
                        invalid_refs=sorted(invalid),
                    )
                binding = item.model_copy(update={"basis_ids": tuple(dict.fromkeys(refs))})
                if binding not in bindings:
                    bindings.append(binding)
                findings = tuple(ref for ref in refs if ref in available_basis)
                data[target] = tuple(dict.fromkeys((*data[target], *findings)))
                if field == "supports":
                    data["finding_refs"] = tuple(dict.fromkeys((*data["finding_refs"], *findings)))
                grounded = {basis for ref in refs for basis in claim_material.get(ref, ())}
                for ref_field, available in (("evidence_refs", current_evidence), ("span_refs", current_spans)):
                    explicit = visible_evidence if ref_field == "evidence_refs" else visible_spans
                    data[ref_field] = tuple(dict.fromkeys(
                        (*data[ref_field], *(ref for ref in refs if ref in explicit),
                         *sorted(grounded & available)),
                    ))
            data[field] = tuple(bindings)
        directional = {"SUPPORTED", "REFUTED", "PROVISIONAL"}
        if "evidence_assessment" in update.model_fields_set:
            if update.evidence_assessment in directional and not any(
                data[field] for field in (
                    "evidence_refs", "finding_refs", "supported_findings",
                    "conflicting_findings", "span_refs",
                )
            ):
                raise _HypothesisUpdateViolation(
                    "HYPOTHESIS_ASSESSMENT_REQUIRES_EVIDENCE", index, update.ref, "evidence_assessment",
                    "Cite applicable evidence, leave the candidate unassessed, or record UNDETERMINED.",
                    hypothesis_exists=prior is not None,
                )
            data["evidence_assessment"] = update.evidence_assessment
        elif lost_basis and data.get("evidence_assessment") in directional:
            data["evidence_assessment"] = None
        if "unknowns" in update.model_fields_set:
            data["unresolved_preconditions"] = update.unknowns
        if "rivals" in update.model_fields_set:
            data["alternative_to"] = update.rivals
        linked_open = any(
            update.ref in item.hypothesis_refs and item.status == "OPEN"
            for item in context.epistemic_state.critical_unknowns
        ) or any(update.ref in item.hypothesis_refs for item in proposal.critical_unknowns)
        data["explanation_status"] = (
            "CONTRADICTED" if set(data.get("conflicting_findings", ())) & terminal
            else "INCOMPLETE" if data.get("unresolved_preconditions") or data.get("necessary_unknown_refs") or linked_open
            else "ADEQUATE" if data.get("supported_findings") or any(item.basis_ids for item in data["supports"])
            else "INCOMPLETE"
        )
        data["assessment"] = "RETAINED" if prior is not None else "PROPOSED"
        hypotheses.append(Hypothesis.model_validate(data))
    return DiagnosisTurn.model_construct(
        hypotheses=tuple(hypotheses),
        candidate_interpretations=proposal.candidate_interpretations,
        critical_unknowns=proposal.critical_unknowns,
        question_dispositions=proposal.question_dispositions,
        action=proposal.action,
    )


def _bind_verification_goal(
    proposal: VerificationGoalProposal | VerificationGoal,
    *,
    case_id: str,
    diagnosis_revision: int,
    scope_id: str,
    goal_ids: set[str],
) -> VerificationGoal:
    if isinstance(proposal, VerificationGoal):
        return proposal
    index = len(goal_ids) + 1
    goal_id = f"goal:{case_id}:{diagnosis_revision}:{index}"
    while goal_id in goal_ids:
        index += 1
        goal_id = f"goal:{case_id}:{diagnosis_revision}:{index}"
    return proposal.bind(
        goal_id=goal_id,
        case_id=case_id,
        diagnosis_revision=diagnosis_revision,
        requested_scope_ref=scope_id,
        evaluation_context_ref=f"eval:{case_id}",
    )


def _review_turn(
    turn: DiagnosisTurn,
    *,
    context: ContextPack,
    task: TaskContract,
    known_hypotheses: set[str],
    revision: int,
    required_stop: str | None,
    hypothesis_lineage: tuple[HypothesisLineage, ...] = (),
    finding_claims: Mapping[str, str] | None = None,
) -> _AdmissionVerdict | None:
    if required_stop is not None and turn.decision is DiagnosisDecision.CONTINUE:
        reason = f"{required_stop}: further investigation is unavailable"
        return _AdmissionVerdict(reason=reason, feedback=reason)

    # L4 归因硬闸门（P0-1）：$E$ 设备不能成为根因归因目标，但仍可作证据来源。
    # 这里刻意只校验 `fault_targets`，不校验 `finding_refs`：被排除设备上的证据、
    # 依赖与传播节点依旧合法（读 ≠ 归因）。`ensure_hypothesis_fault_targets` 是
    # 唯一判定入口，本函数把其 PermissionDenied 转成结构化、可解释、可修复的反馈。
    excluded_by_ref: dict[str, tuple[str, ...]] = {}
    for hypothesis in turn.hypotheses:
        try:
            ensure_hypothesis_fault_targets(
                task, hypothesis.fault_targets, hypothesis_id=hypothesis.ref
            )
        except PermissionDenied:
            excluded_by_ref[hypothesis.ref] = tuple(
                sorted(excluded_fault_targets_named(task, hypothesis.fault_targets))
            )
    if excluded_by_ref:
        refs = tuple(sorted(excluded_by_ref))
        targets = {
            target
            for values in excluded_by_ref.values()
            for target in values
        }
        targets = tuple(sorted(targets))
        constraints = tuple(sorted(task.excluded_fault_targets))
        issue = HypothesisAdmissionIssue(
            code="EXCLUDED_FAULT_TARGET",
            rejected_hypothesis_refs=refs,
            rejected_fault_targets=targets,
            constraints=constraints,
            reason=(
                "EXCLUDED_FAULT_TARGET: an excluded device may be used as an evidence "
                "source, propagation node, or dependency, but may not be named as the "
                "candidate root cause fault target. If the evidence points to an excluded "
                "device, explain the conflict with the task constraint and keep the attribution "
                f"unapproved. Excluded targets: {', '.join(targets)}."
            ),
        )
        return _AdmissionVerdict(
            reason="EXCLUDED_FAULT_TARGET",
            feedback=issue.model_dump(mode="json"),
            rejected_hypothesis_refs=refs,
            rejected_fault_targets=targets,
            constraints=constraints,
        )

    declared = known_hypotheses | {item.ref for item in turn.hypotheses}
    if any(set(item.hypothesis_refs) - declared for item in turn.critical_unknowns):
        reason = "UNKNOWN_CRITICAL_UNKNOWN_HYPOTHESIS: use committed or newly proposed refs"
        return _AdmissionVerdict(reason=reason, feedback=reason)
    visible_evidence = {
        row.evidence_id for row in context.evidence_summary
        if row.active and row.epoch_match is not EpochMatch.MISMATCH
    }
    for index, hypothesis in enumerate(turn.hypotheses):
        if invalid_ev := _sorted_json_list(set(hypothesis.evidence_refs) - visible_evidence):
            reason = "INVALID_HYPOTHESIS_EVIDENCE_REFS: cite visible current Evidence IDs"
            return _AdmissionVerdict(reason=reason, feedback={
                "stage": "HOST_ADMISSION",
                "code": "INVALID_HYPOTHESIS_EVIDENCE_REFS",
                "field_path": f"hypotheses[{index}].evidence_refs",
                "constraint": "VISIBLE_CURRENT_EVIDENCE_REFS",
                "hypothesis_ref": hypothesis.ref,
                "invalid_refs": invalid_ev,
                "available_evidence_refs": _sorted_json_list(visible_evidence),
                "allowed_corrections": [
                    "Use evidence_refs only for Evidence IDs in evidence_summary. "
                    "Use span_refs for retained spans; use question_dispositions.basis_refs "
                    "for an observation whose raw window was delivered.",
                ],
                "committed": False,
                "reason": reason,
            })

    for index, interp in enumerate(turn.candidate_interpretations):
        if invalid_ev := _sorted_json_list(set(interp.evidence_refs) - visible_evidence):
            reason = "INVALID_INTERPRETATION_EVIDENCE_REFS"
            return _AdmissionVerdict(reason=reason, feedback={
                "stage": "HOST_ADMISSION", "code": reason,
                "field_path": f"candidate_interpretations[{index}].evidence_refs",
                "interpretation_ref": interp.ref, "invalid_refs": invalid_ev,
                "available_evidence_refs": _sorted_json_list(visible_evidence),
                "reason": "Use active current Evidence IDs from context_pack.evidence_summary.",
                "committed": False,
            })

    available = {
        item.finding.finding_id: item.finding.assertion_truth
        for item in context.finding_summary
        if item.epoch_match is EpochMatch.MATCH and not item.unavailable_evidence_refs
    }
    terminal = {ref for ref, truth in available.items() if truth in TERMINAL_TRUTHS}
    for index, hypothesis in enumerate(turn.hypotheses):
        refs = set(hypothesis.finding_refs)
        if invalid_f := _sorted_json_list(refs - available.keys()):
            reason = "INVALID_FINDING_REFS: use current Finding IDs from ContextPack"
            return _AdmissionVerdict(reason=reason, feedback={
                "stage": "HOST_ADMISSION",
                "code": "INVALID_FINDING_REFS",
                "field_path": f"hypotheses[{index}].finding_refs",
                "constraint": "CURRENT_FINDING_REFS",
                "hypothesis_ref": hypothesis.ref,
                "invalid_refs": invalid_f,
                "available_finding_refs": _sorted_json_list(available.keys()),
                "allowed_corrections": [
                    "Cite only current Finding IDs from context_pack.finding_summary, or omit finding_refs.",
                ],
                "committed": False,
                "reason": reason,
            })
    # L4-P2 最小解释结构闸门（§5.2/5.4，gap 对照分析 §10.1“最小档”）。
    # 宿主只核稿**结构自洽**与**引用完整性**，绝不把模型的自评当真值来源：
    # 支持关系必须落在已引用 Findings 内；冲突必须落在当前可用 Findings 内；
    # 声明决定性反证（CONTRADICTED）必须至少点名一条冲突 Finding，否则
    # “被反驳”就是无证据托底的自述（INV-13 / 无 LLM 注入检查结论）。
    for index, hypothesis in enumerate(turn.hypotheses):
        if not set(hypothesis.supported_findings) <= set(hypothesis.finding_refs):
            reason = (
                "INVALID_SUPPORTED_FINDINGS: supported_findings must be a subset "
                "of finding_refs (SUPPORTS §5.2); cite the supporting Findings first."
            )
            return _AdmissionVerdict(reason=reason, feedback={
                "code": "INVALID_SUPPORTED_FINDINGS",
                "field_path": f"hypotheses[{index}].supported_findings",
                "hypothesis_ref": hypothesis.ref,
                "supported_findings": _sorted_json_list(hypothesis.supported_findings),
                "finding_refs": _sorted_json_list(hypothesis.finding_refs),
                "committed": False,
                "reason": reason,
            })
        if hypothesis.conflicting_findings and not (
            set(hypothesis.conflicting_findings) <= available.keys()
        ):
            reason = (
                "INVALID_CONFLICTING_FINDINGS: conflicting_findings must cite current "
                "Finding IDs from ContextPack"
            )
            return _AdmissionVerdict(reason=reason, feedback={
                "code": "INVALID_CONFLICTING_FINDINGS",
                "field_path": f"hypotheses[{index}].conflicting_findings",
                "hypothesis_ref": hypothesis.ref,
                "conflicting_findings": _sorted_json_list(hypothesis.conflicting_findings),
                "available_finding_ids": _sorted_json_list(available),
                "committed": False,
                "reason": reason,
            })
        if hypothesis.explanation_status == "CONTRADICTED" and not set(hypothesis.conflicting_findings) & terminal:
            reason = (
                "UNGROUNDED_CONTRADICTION: explanation_status=CONTRADICTED requires at "
                "least one conflicting_finding naming the counter-evidence (X dimension §5.4)"
            )
            return _AdmissionVerdict(reason=reason, feedback={
                "code": "UNGROUNDED_CONTRADICTION",
                "field_path": f"hypotheses[{index}].explanation_status",
                "hypothesis_ref": hypothesis.ref,
                "committed": False,
                "reason": reason,
            })

    # Phase 2 假设级谱系闸门（确定性消费 `hypothesis_lineage`）：
    # 同一底层物理采样派生出的多条证据被当作“多次独立交叉印证”，正是 INV-10 要防的
    # 过度加权。当一条假设引用 >=2 条 Finding、且这些 Finding 依托的证据全部回溯到
    # **同一次物理采样**（`source_observation_count == 1` 且存在 >=2 条证据）时，
    # 拒绝该“独立性表述”。这里**绝不要求补采**（单一充分源即可维持该假设——
    # Phase 2 不变式 4）：修复方式是改述（只明确引用那一条源、或去掉“独立印证”的
    # 措辞），而不是加大读取。未提供谱系投影时闸门静默放行（缺省默认空元组）。
    lineage_by_ref = {item.hypothesis_ref: item.lineage for item in hypothesis_lineage}
    claims_map = finding_claims or {
        item.finding.finding_id: dumps(item.claim.model_dump(mode="json"), sort_keys=True)
        for item in context.finding_summary
    }
    for hypothesis in turn.hypotheses:
        refs = set(hypothesis.finding_refs)
        if len(refs) < 2:
            continue
        lineage = lineage_by_ref.get(hypothesis.ref)
        if lineage is None or lineage.evidence_count < 2 or lineage.source_observation_count != 1:
            continue
        # Distinct complementary claims (e.g. policy binding + policy evaluation) from one
        # observation are allowed in logical conjunction; only redundant corroboration of
        # the same claim from one observation is rejected as NON_INDEPENDENT_SOURCE.
        distinct_claims = {claims_map[ref] for ref in refs if ref in claims_map}
        if len(distinct_claims) == len(refs):
            continue
        shared = lineage.known_shared_sources
        shared_evidence_ids = sorted(
            evidence_id for group in shared for evidence_id in group.evidence_ids
        )
        shared_note = (
            ", ".join(shared_evidence_ids) if shared_evidence_ids else "one observation"
        )
        issue = HypothesisAdmissionIssue(
            code="NON_INDEPENDENT_SOURCE",
            rejected_hypothesis_refs=(hypothesis.ref,),
            constraints=(hypothesis.ref,),
            reason=(
                "NON_INDEPENDENT_SOURCE: the findings cited together all derive from a "
                "single physical observation; treating them as independent corroboration "
                "would double-count one sampling (INV-10). No re-acquisition is required: "
                "re-propose this hypothesis citing only the single underlying source "
                f"explicitly. Shared source evidence: {shared_note}."
            ),
        )
        return _AdmissionVerdict(
            reason="NON_INDEPENDENT_SOURCE",
            feedback=issue.model_dump(mode="json"),
            rejected_hypothesis_refs=(hypothesis.ref,),
        )
    return None


def _goal_reference_issue(
    goal: VerificationGoal,
    turn: DiagnosisTurn,
    context: ContextPack,
    goal_ids: set[str],
) -> VerificationReferenceIssue | None:
    if not (goal.critical_unknown_refs or goal.hypothesis_refs):
        return VerificationReferenceIssue(
            field="goal.hypothesis_refs",
            code="MISSING_GOAL_REFERENCE",
            invalid_refs=(),
            reference_source=(
                "reference at least one new or committed hypothesis or critical_unknown"
            ),
        )
    active_evidence = {
        item.evidence_id: item.subject_key
        for item in context.evidence_summary
        if item.active and item.epoch_match is EpochMatch.MATCH
    }
    for field, requested, allowed, source in (
        ("case_id", (goal.case_id,), {context.case_id}, "context_pack.case_id"),
        (
            "requested_scope_ref",
            (goal.requested_scope_ref,),
            {context.investigation_scope.scope_id},
            "context_pack.investigation_scope.scope_id",
        ),
        (
            "evaluation_context_ref",
            (goal.evaluation_context_ref,),
            {f"eval:{context.case_id}"},
            "evaluation_context_ref in the runtime input",
        ),
        (
            "hypothesis_refs",
            goal.hypothesis_refs,
            {item.ref for item in turn.hypotheses}
            | {item.ref for item in context.epistemic_state.hypotheses},
            "new or committed hypotheses",
        ),
        (
            "critical_unknown_refs",
            goal.critical_unknown_refs,
            {item.ref for item in turn.critical_unknowns}
            | {item.ref for item in context.epistemic_state.critical_unknowns},
            "new or committed critical unknowns",
        ),
        (
            "finding_refs",
            goal.finding_refs,
            {item.finding.finding_id for item in context.finding_summary},
            "current context_pack.finding_summary",
        ),
        (
            "evidence_refs",
            goal.evidence_refs,
            active_evidence.keys(),
            "active, epoch-matched context_pack.evidence_summary",
        ),
        (
            "object_refs",
            goal.object_refs,
            set(active_evidence.values()),
            "subject_key in the active, epoch-matched context_pack.evidence_summary",
        ),
        (
            "causal_link_refs",
            goal.causal_link_refs,
            set(),
            "omit causal_link_refs when no causal link registry is supplied",
        ),
        (
            "parent_goal_ref",
            (goal.parent_goal_ref,) if goal.parent_goal_ref else (),
            goal_ids,
            "previously issued goals for this Case",
        ),
    ):
        if invalid := tuple(sorted(set(requested) - allowed)):
            return VerificationReferenceIssue(
                field=f"goal.{field}",
                code="INVALID_GOAL_REFERENCE",
                invalid_refs=invalid,
                reference_source=source,
            )
    return None


def _build_certainty_disclaimer(
    *,
    stop_code: str,
    stop_reason: str,
    unresolved_unknowns: Sequence[object],
    trace_events: Sequence[Mapping[str, object]],
    observations: Sequence[object],
    competing_hypotheses: bool,
    has_terminal_findings: bool,
    archive_failed: bool,
) -> str:
    """Build an accurate certainty disclaimer from actual stop reasons and unresolved state."""
    reason_codes: set[str] = {stop_code}
    blocked_reasons: set[str] = set()
    has_open_unknown = False
    for item in unresolved_unknowns:
        status = getattr(item, "status", None)
        if status == "OPEN":
            has_open_unknown = True
        blocked_reason = getattr(item, "blocked_reason", None)
        if isinstance(blocked_reason, str) and blocked_reason:
            blocked_reasons.update(part.strip() for part in blocked_reason.split(";"))

    for event in trace_events:
        if event.get("kind") != "verification_report":
            continue
        payload = event.get("payload")
        if not isinstance(payload, Mapping):
            continue
        report_stop = payload.get("stop_reason")
        if isinstance(report_stop, str):
            reason_codes.add(report_stop)
        for code in payload.get("reason_codes", ()):
            if isinstance(code, str):
                reason_codes.add(code)

    obs_failed = archive_failed or any(
        getattr(obs, "raw_archive_status", None) == "FAILED"
        or getattr(getattr(obs, "status", None), "value", getattr(obs, "status", None))
        in {"FAILED", "TIMED_OUT"}
        for obs in observations
    )
    obs_permission = any(
        getattr(obs, "error_code", None) in {"PERMISSION_DENIED", "READ_NOT_AUTHORIZED"}
        for obs in observations
    )

    all_codes = reason_codes | blocked_reasons
    limitations: list[str] = []
    if all_codes & {"UNSUPPORTED", "UNSUPPORTED_SEMANTICS", "PREDICATE_UNREGISTERED", "CAPABILITY_UNAVAILABLE"}:
        limitations.append("predicate or verification capability unsupported")
    if all_codes & {"CHECKER_UNAVAILABLE", "REQUIREMENT_RULE_UNAVAILABLE"}:
        limitations.append("deterministic Checker unavailable")
    if (
        obs_permission
        or bool(all_codes & {"PERMISSION_DENIED", "READ_NOT_AUTHORIZED", "ASSIGNMENT_REJECTED"})
        or "READ_NOT_AUTHORIZED" in stop_reason
        or "PERMISSION_DENIED" in stop_reason
    ):
        limitations.append("read or verification permission denied")
    if all_codes & {
        "INVESTIGATION_BUDGET_EXHAUSTED",
        "LLM_CALL_BUDGET_EXHAUSTED",
        "BUDGET_EXCEEDED",
        "VERIFICATION_BUDGET_EXHAUSTED",
        "SUPERVISOR_TURN_LIMIT",
        "ROUND_LIMIT",
        "DEADLINE_REACHED",
        "DIAGNOSIS_READ_DEADLINE",
        "DIAGNOSIS_ADMISSION_RETRY_EXHAUSTED",
    }:
        limitations.append("resource budget or turn/deadline limit exhausted")
    if obs_failed or bool(
        all_codes & {
            "RAW_OUTPUT_ARCHIVE_FAILED",
            "SUPERVISOR_MODEL_FAILED",
            "PLANNER_MODEL_FAILED",
            "CHECKER_EXECUTION_FAILED",
        }
    ):
        limitations.append("read or verification execution failed")
    if (
        has_open_unknown
        or bool(all_codes & {"NO_PROGRESS", "EVIDENCE_REQUIRED", "MISSING_EVIDENCE"})
        or (stop_code == "ABSTAIN" and not has_terminal_findings and not limitations)
    ):
        limitations.append("insufficient field evidence or unresolved critical unknowns")
    if competing_hypotheses:
        limitations.append("multiple competing explanations remain unresolved")
    if not limitations:
        limitations.append(f"undetermined limitation ({stop_code})")

    return (
        "Diagnosis abstained due to: "
        + "; ".join(limitations)
        + ". Candidate interpretations and hypotheses grounded in raw EvidenceSpans "
        "do not constitute deterministic Checker verdicts and do not grant repair authorization."
    )


def _route_input_issue(
    call: VerificationCall,
    case: CaseRecord,
    scope: InvestigationScope,
    ledger: InMemoryEvidenceLedger,
    epochs: ContextEpochs,
) -> VerificationReferenceIssue | None:
    ref = call.goal.route_input_evidence_ref
    if ref is None:
        return None

    def rejected(code: str, source: str) -> VerificationReferenceIssue:
        return VerificationReferenceIssue(
            field="goal.route_input_evidence_ref", code=code,
            invalid_refs=(ref,), reference_source=source,
        )

    record = next((item for item in ledger.active_for_case(case.case_id)
                   if item.evidence_id == ref), None)

    # 输入证据的“读哪个视图”由策略阶段决定（Pilot-B 起逐 Peer 视图可验证）：
    # - `bgp_import` 的输入是“从某个 Peer 收到、还没过入向策略”的实际 NLRI，
    #   必须来自 `adj_rib_in_pre_policy`（8 段域，Peer 在 index 5）；
    # - `bgp_export` 的输入是“本机已选定的在 Loc-RIB 里的路由”（7 段域）。
    # 一个验证调用里所有策略目标阶段必须一致，混合方向的目标拒绝。
    targets = tuple(target for target in call.targets if target.prefix is not None)
    if not targets:
        return rejected(
            "ROUTE_INPUT_TARGET_MISMATCH",
            "Provide a policy target with a concrete NLRI prefix for the observed route.",
        )
    stages = {target.stage for target in targets}
    if stages - {"bgp_import", "bgp_export"}:
        return rejected(
            "ROUTE_INPUT_TARGET_MISMATCH",
            "Policy route input is only defined for bgp_import / bgp_export targets.",
        )
    if len(stages) != 1:
        return rejected(
            "ROUTE_INPUT_TARGET_MISMATCH",
            "Route input evidence cannot bind both an import and an export policy stage.",
        )
    stage = next(iter(stages))
    if stage == "bgp_import":
        expected_table = "adj_rib_in_pre_policy"
        expected_len = 8
        semantics_index = 7
    else:
        expected_table = "loc_rib"
        expected_len = 7
        semantics_index = 6

    if (
        call.requested_operation != READ_DEVICE_CONFIG
        or record is None or record.capability != READ_BGP_ROUTE
        or record.origin is not EvidenceOrigin.OBSERVED_STATE
        or record.coverage.completeness is not CoverageCompleteness.COMPLETE
        or record.fact.get("present") is not True
        or epochs.config_epoch is None or epochs.config_epoch != record.version.config_epoch
        or epochs.state_epoch is None or epochs.state_epoch != record.version.state_epoch
    ):
        return rejected(
            "ROUTE_INPUT_EVIDENCE_UNAVAILABLE",
            "Use active same-epoch selected-route evidence with a complete observation.",
        )

    try:
        domain = loads(record.coverage.domain)
    except ValueError:
        domain = None
    if not (
        isinstance(domain, list) and len(domain) == expected_len and domain[0] == "BGP_ROUTE"
        and all(isinstance(value, str) for value in domain)
        and domain[4] == expected_table
        and domain[semantics_index] in {"exact_prefix", "covering_prefixes", "longest_prefix_match"}
        and record.subject_key == record.coverage.domain
        and case.task.can_read(domain[1]) and scope.observes(domain[1])
    ):
        return rejected(
            "ROUTE_INPUT_SCOPE_MISMATCH",
            f"Use an authorized {expected_table} evidence scope for the {stage} policy stage.",
        )
    prefixes = record.fact.get("observed_prefixes")
    if not isinstance(prefixes, list) or len(prefixes) != 1 or not isinstance(prefixes[0], str):
        return rejected(
            "ROUTE_INPUT_UNRESOLVED",
            "Select evidence for one actual NLRI. If multiple routes cover the address, "
            "observe the relevant route separately before evaluating its policy.",
        )
    if any(
        (target.device, target.vrf, target.afi_safi, target.prefix)
        != (domain[1], domain[2], domain[3], prefixes[0])
        or target.stage != stage
        for target in targets
    ):
        return rejected(
            "ROUTE_INPUT_TARGET_MISMATCH",
            "Use the observed NLRI verbatim as the policy target prefix, in the same VRF and AFI.",
        )
    if stage == "bgp_import":
        # 8 段域里 Peer 在 index 5：被评估的入向策略必须绑定到“观察到收到的那个 Peer”，
        # 不能把 A 收到的路由硬套在 B 的入向策略上。
        peer = domain[5]
        if any(target.peer is None or target.peer != peer for target in targets):
            return rejected(
                "ROUTE_INPUT_TARGET_MISMATCH",
                "Use the observed peer verbatim as the policy input peer for the import stage.",
            )
    return None


def _bind_delivered_route_input(
    call: VerificationCall,
    candidate_refs: tuple[str, ...],
    delivered_refs: set[str],
    case: CaseRecord,
    scope: InvestigationScope,
    ledger: InMemoryEvidenceLedger,
    epochs: ContextEpochs,
) -> VerificationCall:
    """Bind only a uniquely applicable route already delivered to the proposer."""
    if (
        call.requested_operation != READ_DEVICE_CONFIG
        or not call.targets
        or any(target.prefix is None or target.stage not in {"bgp_import", "bgp_export"}
               for target in call.targets)
        or call.goal.route_input_evidence_ref is not None
        or call.goal.route_input_finding_ref is not None
    ):
        return call
    matches = []
    for ref in dict.fromkeys(candidate_refs):
        if ref not in delivered_refs:
            continue
        candidate = call.model_copy(update={"goal": call.goal.model_copy(
            update={"route_input_evidence_ref": ref},
        )})
        if _route_input_issue(candidate, case, scope, ledger, epochs) is None:
            matches.append(ref)
    if len(matches) != 1:
        return call
    return call.model_copy(update={"goal": call.goal.model_copy(
        update={"route_input_evidence_ref": matches[0]},
    )})


def _goal_key(call: VerificationCall, context: ContextPack) -> tuple[object, ...]:
    goal = call.goal
    return (
        context.investigation_scope.revision,
        context.task_constraints.revision,
        context.target_epochs.config_epoch,
        context.target_epochs.state_epoch,
        call.requested_operation,
        goal.route_input_evidence_ref,
        tuple(
            sorted(dumps(target.model_dump(mode="json"), sort_keys=True) for target in call.targets)
        ),
        goal.purpose,
        tuple(sorted(goal.hypothesis_refs)),
        tuple(sorted(goal.critical_unknown_refs)),
        tuple(sorted(getattr(goal, "causal_link_refs", ()))),
        tuple(sorted(goal.object_refs)),
        tuple(sorted(goal.finding_refs)),
        tuple(sorted(goal.evidence_refs)),
        tuple(sorted(goal.span_refs)),
        goal.parent_goal_ref,
        goal.assessment_scope,
        goal.causal_scope,
        # A peer selector alone does not express which property the verifier should check.
        goal.question,
    )


def _approved_turn_detail_evidence_ids(
    approved_turn: DiagnosisTurn | EpistemicStateSummary | None,
    pairs: tuple[tuple[AtomicClaim, VerificationFinding], ...],
) -> tuple[str, ...]:
    """Select detail IDs from Findings cited by accepted hypotheses."""
    if approved_turn is None:
        return ()
    by_finding = {finding.finding_id: finding for _, finding in pairs}
    declared = {
        evidence_ref
        for hypothesis in approved_turn.hypotheses
        for finding_ref in hypothesis.finding_refs
        if finding_ref in by_finding
        for evidence_ref in by_finding[finding_ref].evidence_refs
    }
    return tuple(sorted(declared))


async def run_diagnosis(
    *,
    case: CaseRecord,
    scope: InvestigationScope,
    case_context: CaseContext,
    network_context: NetworkContextView,
    capabilities: CapabilityRegistry,
    epochs: ContextEpochs,
    ledger: InMemoryEvidenceLedger,
    model: StructuredModel,
    trace: DiagnosisTrace,
    discovery: DiscoveryPass | None,
    budget: BudgetLedger,
    read_deadline: float,
    read_wall_time_seconds: int,
    max_rounds: int,
    inventory: AttestedInventory,
    capability_probe_issues: Mapping[str, str],
    initial_scoping: InitialScopingLimits | None,
    allow_model_raw_output: bool,
    read_gateway: Callable[
        [CaseRecord, InMemoryObservationStore, str], GatekeepingReadGateway
    ],
    assemble: Callable[
        [
            InvestigationScope,
            VerificationGoal,
            Sequence[InvestigationTarget],
            BudgetLedger,
            str | None,
        ],
        "_Assembly",
    ],
    persist_material: Callable[
        [DomainTransaction, str, InMemoryObservationStore, InMemoryEvidenceLedger], None
    ],
    skill_registry: SkillRegistry | None = None,
    validate_conclusion: Callable[[DiagnosisResult], None] | None = None,
    delegated_scoping_seconds: float = SCOPING_SECONDS,
) -> CaseRunResult:
    store = trace.store
    budget_revision = 0
    current: dict[str, tuple[AtomicClaim, VerificationFinding, Callable[[], bool]]] = {}
    known_hypotheses: set[str] = set()
    goal_ids: set[str] = set()
    assignment_hosts: list[VerificationHost] = []
    answered_goals: dict[tuple[object, ...], tuple[VerificationReport, frozenset[str]]] = {}
    completed_open_goals: dict[tuple[object, ...], tuple[
        VerificationReport, frozenset[str], tuple[str, ...], dict[BudgetResource, int],
    ]] = {}
    approved_turn: DiagnosisTurn | None = None
    pending_read: tuple[DiagnosisReadProposal, AdmittedDiagnosisRead] | None = None
    pending_cli_read: tuple[CliReadProposal, AdmittedDiagnosisRead] | None = None
    pending_skill_load: SkillLoadProposal | None = None
    read_feedback: ReadFeedback | None = None
    question_action: QuestionActionLink | None = None
    latest_question_result: QuestionInvestigationResult | None = None
    acknowledged_question_results: set[str] = set()
    delivered_question_results: set[str] = set()
    pending_question_results: dict[str, QuestionInvestigationResult] = {}
    delivered_question_basis: set[str] = set()
    pending_verification: tuple[DiagnosisTurn, int] | None = None
    question_report: VerificationReport | None = None
    probe_gw = read_gateway(case, InMemoryObservationStore(), "diagnosis.general")
    device_platforms = frozenset(getattr(probe_gw, "_device_platforms", {}).values())
    skill_state = SkillSessionState(
        registry=skill_registry or DEFAULT_SKILL_REGISTRY,
        platforms=device_platforms,
        protocol_domains=frozenset(scope.protocol_domains),
        capabilities=capabilities,
        allowed_operations=frozenset(case.task.allowed_operations - case.task.denied_operations),
    )
    case_skill_loads = 0
    symptom_types = {symptom.symptom_type for symptom in case.task.goal.symptoms}
    stalled_actions: dict[tuple[str, str], dict[str, JsonValue]] = {}
    stalled_devices: tuple[str, ...] = ()
    consecutive_stalls = 0
    scoping_result: ScopingResult | None = None
    scoping_history: list[ScopingResult] = []
    delivered_scoping_id: str | None = None
    pending_scoping: tuple[ScopingGoal, int, str] | None = None
    previous_delegations: dict[str, tuple[object, ...]] = {}
    model_calls_remaining = getattr(model, "remaining_calls", lambda: None)
    raw_reads: dict[tuple[str, str | None, str | None], str] = {}
    pending_access: EvidenceAction | None = None
    committed_observations = list(discovery.observations if discovery else ())
    if store is not None:
        with store.transaction(write=False) as tx:
            committed_observations = list(tx.observations(case.case_id))
            scoping_history.extend(tx.scoping_results(case.case_id))
        if scoping_history:
            scoping_result = scoping_history[-1]
    for observation in committed_observations:
        if observation.request is not None and (
            observation.payload.get("config_epoch"), observation.payload.get("state_epoch")
        ) == (epochs.config_epoch, epochs.state_epoch):
            if digest := _complete_stdout_digest(observation):
                raw_reads[diagnosis_read_key(observation.request, epochs)] = digest
    archive_failed = any(o.raw_archive_status == "FAILED" for o in committed_observations)
    uncommitted_read: ReadFeedback | None = None
    read_evidence: dict[tuple[str, str | None, str | None], tuple[str, ...]] = {}
    read_results: dict[tuple[str, str | None, str | None], ReadFeedback] = {}
    if discovery:
        increments = {row.observation_id: row for row in discovery.increments}
        for observation in discovery.observations:
            increment = increments.get(observation.observation_id)
            if (
                observation.request is not None and not observation.truncated
                and increment is not None
                and increment.evidence_status is EvidenceReadStatus.ACQUIRED
            ):
                refs = tuple(
                    row.evidence_id for row in ledger.active_for_case(case.case_id)
                    if row.observation_id == observation.observation_id
                    and row.fact.get("kind") != "raw_cli"
                )
                if refs:
                    read_evidence[diagnosis_read_key(observation.request, epochs)] = refs
    interpreter = ObservationInterpreter(capabilities)
    model_seconds = getattr(model, "remaining_seconds", lambda: None)

    def read_seconds() -> float:
        remaining = read_deadline - monotonic()
        seconds = model_seconds()
        return remaining if seconds is None else min(remaining, seconds)

    known_results: set[tuple[str, TruthValue]] = set()
    known_gaps: set[tuple[int, str]] = set()
    known_resolved: set[tuple[object, ...]] = set()
    # L4-P1 持久认识状态：假设/关键未知的跨轮生命周期（宿主侧确定性投影）。
    epistemic = EpistemicState(case_id=case.case_id)
    hypothesis_bindings: dict[str, tuple[tuple[str, int], ...]] = {}
    completed_reports: dict[str, VerificationReport] = {}
    epistemic_commits: list[EpistemicCommit] = []
    historical_findings: dict[str, VerificationFinding] = {}
    completed_assessments: dict[str, tuple[VerificationHost, VerificationAssignment]] = {}
    delivered_direct_assessments: dict[str, tuple[str, str]] = {}
    no_progress = 0
    installed_verification_operations = VERIFICATION_OPERATIONS & capabilities.operations
    verification_operations = (
        installed_verification_operations & case.task.allowed_operations
    ) - case.task.denied_operations
    running = case.advance(CaseStatus.RUNNING)
    if store is not None:
        with store.transaction() as tx:
            tx.replace(running, case.revision)
            tx.create_budget(case.case_id, "VERIFICATION", budget)
            tx.append_inventory(case.case_id, inventory)
    case = running
    formal_result: DiagnosisResult | None = None
    decision_conflict = False

    def persist_failure(error: Exception) -> None:
        import traceback
        traceback.print_exception(error)
        details: dict[str, JsonValue] = {
            "status": CaseStatus.FAILED.value, "error_type": type(error).__name__,
            "reason": str(error),
            "budget_used": {key.value: value for key, value in budget.used.items()},
        }

        if uncommitted_read is not None:
            details.update(
                request_id=uncommitted_read.request.request_id,
                adapter_calls=uncommitted_read.adapter_calls,
                physical_reads=uncommitted_read.physical_reads,
                read_commit="ROLLED_BACK",
            )

        def fail(tx: DomainTransaction) -> None:
            tx.replace(case.advance(CaseStatus.FAILED), expected_revision=case.revision)

        trace.append("diagnosis_failed", details, commit=fail)

    def persist_budget(tx: DomainTransaction) -> None:
        nonlocal budget_revision
        tx.replace_budget(case.case_id, "VERIFICATION", budget, expected_revision=budget_revision)
        budget_revision, _ = tx.budget(case.case_id, "VERIFICATION")

    def local_access(
        actor: str, seconds: Callable[[], float], goal: PathGoal | None = None,
        *, access_budget: BudgetLedger | None = None, carry_delivered_text: bool = False,
        permits_observation: Callable[[ObservationRecord], bool] | None = None,
        permits_raw: Callable[[ObservationRecord], bool] | None = None,
        availability: Callable[[BudgetResource], int] | None = None,
        observation_is_fresh: Callable[[ObservationRecord], bool] | None = None,
    ) -> EvidenceAccess | None:
        if store is None:
            return None
        return EvidenceAccess(
            store=store, case=lambda: case, actor=actor, allow_text=allow_model_raw_output,
            budget=budget if access_budget is None else access_budget,
            trace=trace, epochs=epochs, remaining_seconds=seconds,
            permits_observation=permits_observation,
            permits_raw=permits_raw,
            project_retained_text=permits_observation is not None,
            carry_delivered_text=carry_delivered_text,
            availability=availability, observation_is_fresh=observation_is_fresh,
            persist_budget=persist_budget,
            relations=read_relation_projection if permits_observation is None else None,
            path_query=(
                (lambda requested: query_path(requested, goal=goal, seconds=seconds()))
                if permits_observation is None else None
            ),
        )

    def current_pairs() -> tuple[tuple[AtomicClaim, VerificationFinding], ...]:
        revised: list[JsonValue] = [
            item.model_dump(mode="json")
            for host in assignment_hosts for item in host.refresh_obligations()
        ]
        if revised:
            trace.append("verification_obligations_revised", {"obligations": revised})
        return tuple((claim, finding) for claim, finding, applies in current.values() if applies())

    def active_evidence_ids() -> frozenset[str]:
        return frozenset(item.evidence_id for item in ledger.active_for_case(case.case_id))

    def record_question_result(result: QuestionInvestigationResult) -> None:
        nonlocal latest_question_result
        latest_question_result = result
        epistemic.record_question_result(result)

    def permits_relation_source(observation: ObservationRecord) -> bool:
        if observation.request is None:
            return False
        try:
            ReadPermissionPolicy(set(case.task.allowed_operations)).check(
                case.task, observation.request,
            )
        except (PermissionDenied, UnsupportedCapability, ContractViolation):
            return False
        return True

    def current_direct_assessment(ref: str) -> bool:
        binding = delivered_direct_assessments.get(ref)
        if binding is None or (completed := completed_assessments.get(binding[0])) is None:
            return False
        host, assignment = completed
        assessment = host.assessment_projection(assignment)
        return (
            assessment is not None and assessment.status in {"SUPPORTED", "REFUTED"}
            and ref in assessment.basis_assessment_refs
        )

    def direct_answer_basis(
        question: CriticalUnknownStateSummary | None, refs: tuple[str, ...],
    ) -> tuple[str, set[str]] | None:
        if question is None:
            return None
        for assessment_ref, (goal_id, question_id) in delivered_direct_assessments.items():
            if question.question_id != question_id:
                continue
            assignment = completed_assessments[goal_id][1]
            if question.question.strip() != assignment.goal.question.strip():
                continue
            report = completed_reports[goal_id]
            row = next(row for row in report.accepted_assessments
                       if row.assessment_id == assessment_ref)
            sources = {
                *row.proposal.span_refs, *row.proposal.finding_refs, *row.proposal.evidence_refs,
            }
            if (
                (assessment_ref in refs or (sources and sources <= set(refs)))
                and current_direct_assessment(assessment_ref)
            ):
                return assessment_ref, sources | {assessment_ref}
        return None

    def question_basis_is_current(
        ref: str, finding_refs: frozenset[str], *, verify_span: bool = False,
    ) -> bool:
        if ref in finding_refs:
            return True
        if ref.startswith("assess:"):
            return current_direct_assessment(ref)
        if ref.startswith("receipt:"):
            return access is not None and bool(access.delivered_answer_receipts(ref))
        if ref.startswith("span:"):
            if access is None or not access.delivered_span(ref, substantive=True):
                return False
            return not verify_span or access.assessment_span_source(ref) is not None
        row = ledger.get(ref)
        if row is None or ref not in active_evidence_ids():
            return False
        if any(
            expected is not None and getattr(row.version, key) != expected
            for key, expected in epochs.model_dump().items()
        ):
            return False
        return any(
            source.observation_id == row.observation_id
            and source.status is ObservationStatus.SUCCEEDED and not source.truncated
            and permits_relation_source(source)
            for source in committed_observations
        )

    def structural_projection(
        findings: Sequence[tuple[AtomicClaim, VerificationFinding]],
        staged: ScopingResult | None = None,
        *, permitted: Callable[[ObservationRecord], bool] | None = None,
        role_access: EvidenceAccess | None = None,
    ) -> RelationProjection:
        inventories = ()
        if store is not None:
            with store.transaction(write=False) as tx:
                inventories = tx.inventories(case.case_id)
        results = (*scoping_history, staged) if staged is not None else tuple(scoping_history)
        span_refs = {
            ref for result in results for _, candidate in result_candidates(result)
            for ref in candidate.span_refs
        }
        span_access = access if permitted is None else role_access
        spans = tuple(
            span for ref in sorted(span_refs)
            if span_access is not None and (span := span_access.visible_span(ref)) is not None
        )
        return project_relations(
            view=network_context, results=results,
            observations=committed_observations, spans=spans, ledger=ledger, epochs=epochs,
            capabilities=capabilities, inventories=inventories, permits=permitted or permits_relation_source,
            invalidations=ledger.invalidations, findings=findings,
        )

    def refresh_projection_evidence() -> None:
        nonlocal case, decision_conflict
        if store is not None:
            with store.transaction(write=False) as tx:
                if decision_conflict:
                    stored = tx.get(case.case_id)
                    if stored.status is CaseStatus.RUNNING:
                        case = stored
                    decision_conflict = False
                for event in tx.case_invalidations(case.case_id):
                    if ledger.get(event.evidence_id) is not None:
                        ledger.record_invalidation(event)

    def read_relation_projection() -> RelationProjection:
        refresh_projection_evidence()
        return structural_projection(current_pairs())

    def query_path(
        requested: PathGoal | None, *, goal: PathGoal | None, seconds: float,
    ) -> PathResult:
        if goal is not None and requested is not None and requested != goal:
            raise ContractViolation("PATH_GOAL_OUTSIDE_DELEGATION")
        selected = goal or requested
        if selected is None:
            selected = next(
                (result.goal.path_goal for result in reversed(scoping_history)
                 if result.goal.path_goal is not None), None,
            )
        if selected is None:
            raise ContractViolation("PATH_GOAL_REQUIRED")
        deadline = monotonic() + max(0, seconds)
        projection = read_relation_projection()
        return reconstruct_path(
            selected, projection, current_path_evidence, deadline=deadline,
        ).model_copy(update={"case_revision": case.revision})

    def current_path_evidence(ref: str) -> EvidenceRecord | None:
        record = ledger.get(ref)
        return record if record is not None and not ledger.invalidations(ref) else None

    access = local_access(
        f"diagnosis.general:{uuid4().hex}", read_seconds, carry_delivered_text=True,
    )

    def assessment_records(
        sources: Iterable[tuple[VerificationHost, VerificationAssignment]],
    ) -> tuple[dict[str, AssessmentRecord], dict[str, GoalAssessment]]:
        records: dict[str, AssessmentRecord] = {}
        outcomes: dict[str, GoalAssessment] = {}
        for source_host, source_assignment in sources:
            if (outcome := source_host.assessment_projection(source_assignment)) is None:
                continue
            outcomes[outcome.goal_id] = outcome
            applicable = set(outcome.applicable_assessment_refs)
            rows = {row.premise_id: row for row in source_host.current_assessments(source_assignment)
                    if row.assessment_id in applicable}
            while True:
                available = {ref: row for ref, row in rows.items()
                             if set(row.proposal.requires_premise_refs) <= rows.keys()}
                if available.keys() == rows.keys():
                    break
                rows = available
            records.update((row.assessment_id, row) for row in rows.values())
        return records, outcomes

    def reasoning_graph(
        context: ContextPack, *, refs: Collection[str] = (),
        assignment: VerificationAssignment | None = None,
        host: VerificationHost | None = None,
    ) -> ExplanationGraphSummary:
        sources = list(completed_assessments.values())
        if assignment is not None and host is not None:
            sources.append((host, assignment))
        records, outcomes = assessment_records(sources)
        evidence = {row.evidence_id: row for row in context.evidence_summary
                    if row.active and row.epoch_match is not EpochMatch.MISMATCH}
        spans = {row.span_id: row for row in context.retained_spans}
        findings = {row.finding.finding_id: row for row in context.finding_summary
                    if row.epoch_match is EpochMatch.MATCH and not row.unavailable_evidence_refs}
        hypotheses = {row.ref: row for row in context.epistemic_state.hypotheses}
        bound = {target.goal.goal_id: target.goal.hypothesis_refs for _, target in sources}
        permitted = {
            ref: row for ref, row in records.items()
            if (assignment is None or row.assignment_ref == assignment.assignment_ref
                or bool(set(bound.get(row.goal_id, ())) & hypotheses.keys()))
            and set(row.proposal.evidence_refs) <= evidence.keys()
            and (set(row.grounding_span_refs) | set(row.proposal.span_refs)) <= spans.keys()
            and set(row.proposal.finding_refs) <= findings.keys()
            and (assignment is None or row.assignment_ref == assignment.assignment_ref
                 or (not (row.proposal.interpretation_refs or row.proposal.knowledge_refs)
                     and (row.proposal.evidence_refs or row.grounding_span_refs
                          or row.proposal.span_refs or row.proposal.finding_refs)))
        }
        premises = {(row.assignment_ref, row.premise_id): row.assessment_id for row in permitted.values()}
        selected = {}
        for ref, row in reversed(tuple(permitted.items())):
            if refs and ref not in refs and row.goal_id not in refs and not set(
                bound.get(row.goal_id, ())
            ).intersection(refs):
                continue
            closure = {ref: row}
            pending = [row]
            valid = True
            while pending and valid:
                current_row = pending.pop()
                for premise in current_row.proposal.requires_premise_refs:
                    depends = premises.get((current_row.assignment_ref, premise))
                    if depends is None:
                        valid = False
                        break
                    if depends not in closure:
                        closure[depends] = permitted[depends]
                        pending.append(permitted[depends])
            if valid and len(selected.keys() | closure.keys()) <= 8:
                selected.update(closure)
        selected_goals = {row.goal_id for row in selected.values()}
        if refs and not set(refs) <= (hypotheses.keys() | selected_goals | selected.keys()):
            raise ContractViolation("REASONING_REF_NOT_CURRENT_OR_VISIBLE")
        hypothesis_refs = {ref for goal_id in selected_goals for ref in bound.get(goal_id, ())} | set(refs)
        if assignment:
            hypothesis_refs.update(assignment.goal.hypothesis_refs)
        selected_hypotheses = [row.model_dump(mode="json") for ref, row in hypotheses.items()
                               if ref in hypothesis_refs][:8]
        projected_goals = []
        for ref in sorted(selected_goals):
            outcome = outcomes[ref]
            view = outcome.model_dump(mode="json", include={
                "goal_id", "assignment_ref", "diagnosis_revision", "statement", "status",
                "applicable_assessment_refs", "basis_assessment_refs",
            })
            view["applicable_assessment_refs"] = sorted(set(outcome.applicable_assessment_refs) & selected.keys())
            view["basis_assessment_refs"] = sorted(set(outcome.basis_assessment_refs) & selected.keys())
            if not view["basis_assessment_refs"]:
                view["status"] = None
            if assignment is not None and not view["basis_assessment_refs"] and ref != assignment.goal.goal_id:
                view["statement"] = "Earlier investigation"
            projected_goals.append({
                "assessment": view, "hypothesis_refs": [h for h in bound.get(ref, ()) if h in hypotheses],
                "binding_current": all(
                    h in hypotheses and hypotheses[h].last_revision == revision
                    for h, revision in hypothesis_bindings.get(outcome.assignment_ref, ())
                ),
            })
        cited = {ref for row in selected.values() for ref in (
            *row.proposal.evidence_refs, *row.proposal.finding_refs, *row.proposal.span_refs,
            *row.grounding_span_refs,
        )} | {ref for row in selected_hypotheses for ref in (
            *row["evidence_refs"], *row["finding_refs"], *row["span_refs"],
            *row["supported_findings"], *row["conflicting_findings"],
        )}
        return build_explanation_graph(
            case_id=case.case_id, revision=case.revision,
            evidence_version=evidence_version(epochs, ledger.active_for_case(case.case_id), findings),
            hypotheses=selected_hypotheses, critical_unknowns=[],
            evidence=[{"evidence_id": ref, "observation_id": row.observation_id,
                       "subject_key": row.subject_key} for ref, row in evidence.items() if ref in cited],
            spans=[row.model_dump(mode="json") for ref, row in spans.items() if ref in cited],
            findings=[row.finding.model_dump(mode="json") | {"epoch_match": "MATCH"}
                      for ref, row in findings.items() if ref in cited],
            assessment_records=(row for ref, row in records.items() if ref in selected),
            open_assessments=projected_goals,
        )

    def shared_claim_material(context: ContextPack) -> dict[str, tuple[str, ...]]:
        records, _ = assessment_records(completed_assessments.values())
        graph = reasoning_graph(context)
        eligible = {node.id for node in graph.nodes if node.kind == "assessment_record"}
        # Explicit lookups may have selected a different bounded neighborhood.
        for ref in delivered_claims - eligible:
            if ref in records:
                try:
                    selected = reasoning_graph(context, refs=(ref,))
                except ContractViolation:
                    continue
                eligible.update(node.id for node in selected.nodes if node.kind == "assessment_record")
        spans = {row.span_id: row.observation_id for row in context.retained_spans}
        evidence_by_source: dict[str, list[str]] = {}
        for row in context.evidence_summary:
            if row.active and row.epoch_match is not EpochMatch.MISMATCH and row.fact.get("kind") == "raw_cli":
                evidence_by_source.setdefault(row.observation_id, []).append(row.evidence_id)
        findings = {row.finding.finding_id: row.finding.evidence_refs for row in context.finding_summary}
        premise_records = {(row.assignment_ref, row.premise_id): row for row in records.values()}
        material = {}
        for ref in sorted(eligible):
            row = records[ref]
            if row.proposal.assessment == "UNDETERMINED":
                continue
            basis = set()
            pending = [row]
            seen = set()
            while pending:
                source = pending.pop()
                if source.assessment_id in seen:
                    continue
                seen.add(source.assessment_id)
                proposal = source.proposal
                basis.update(proposal.evidence_refs)
                for finding in proposal.finding_refs:
                    basis.update(findings.get(finding, ()))
                for span in (*proposal.span_refs, *source.grounding_span_refs):
                    basis.add(span)
                    basis.update(evidence_by_source.get(spans.get(span, ""), ()))
                pending.extend(
                    premise_records[(source.assignment_ref, premise)]
                    for premise in proposal.requires_premise_refs
                )
            if basis:
                material[ref] = tuple(sorted(basis))
        return material

    delivered_claims: set[str] = set()

    def current_epistemic() -> EpistemicStateSummary:
        applicable_findings = frozenset(
            finding.finding_id for _, finding in current_pairs()
            if finding.assertion_truth in {TruthValue.TRUE, TruthValue.FALSE}
        )
        epistemic.refresh_resolutions(applicable_findings)
        epistemic.refresh_question_answers(
            lambda ref: question_basis_is_current(ref, applicable_findings),
        )
        summary = epistemic.summary()
        valid_evidence = {
            item.evidence_id for item in ledger.active_for_case(case.case_id)
            if not any(expected and observed and expected != observed for expected, observed in (
                (epochs.config_epoch, item.version.config_epoch),
                (epochs.state_epoch, item.version.state_epoch),
            ))
        }
        valid_findings = {finding.finding_id for _, finding in current_pairs()
                          if set(finding.evidence_refs) <= valid_evidence}
        current_claims, _ = assessment_records(completed_assessments.values())
        return summary.model_copy(update={"hypotheses": tuple(
            project_hypothesis_basis(row, lambda ref: (
                ref in current_claims or ref in valid_findings or ref in valid_evidence or (
                    ref.startswith("span:") and access is not None
                    and access.assessment_span_source(ref) is not None
                )
            )) for row in summary.hypotheses
        )})

    def pack(
        goal: ScopingGoal | None = None, *, relation_refs: tuple[str, ...] = (),
        evidence_refs: tuple[str, ...] = (),
        skills: SkillSessionState | None = None,
        role_access: EvidenceAccess | None = None,
        take_skill_feedback: bool = False,
    ) -> ContextPack:
        refresh_projection_evidence()
        pairs = current_pairs()
        active_ids = active_evidence_ids()
        state = current_epistemic()
        declared_evidence = tuple(
            ref for row in state.hypotheses for ref in row.evidence_refs if ref in active_ids
        )
        finding_evidence = tuple(
            ref for ref in _approved_turn_detail_evidence_ids(state, pairs) if ref in active_ids
        )
        scoping_evidence = (*goal.evidence_refs, *evidence_refs) if goal else (
            scoping_result.evidence_refs if scoping_result else ()
        )
        if goal is None and scoping_result is not None:
            relation_refs = (
                *(row.relation_id for row in scoping_result.relations),
                *(ref for ref, _ in result_candidates(scoping_result)),
            )
        if goal is not None:
            relation_refs = (*relation_refs, *goal.relation_refs)
        goal_hints = tuple(dict.fromkeys((
            *(value for obj in goal.known_objects for value in obj.identity.values()),
            *goal.boundary_devices,
        ))) if goal else ()
        projection = structural_projection(pairs)
        state_skills = skills or skill_state
        state_skills.protocol_domains = frozenset(scope.protocol_domains)
        state_skills.update_active_hypotheses(
            goal.hypothesis_refs if goal else known_hypotheses,
        )
        skill_catalog, omitted_skills = state_skills.catalog()
        knowledge_slices, omitted_knowledge_slices = state_skills.slices()
        projection_access = role_access if goal else access
        focus = ContextPackFocus(
            object_hints=goal_hints,
            evidence_max_items=24 if goal is None else None,
            relation_refs=relation_refs,
            evidence_detail_ids=tuple(dict.fromkeys((
                *(ref for ref in scoping_evidence if ref in active_ids),
                *declared_evidence, *finding_evidence,
            ))),
        )
        feedback = read_feedback
        if feedback is not None and projection_access is not None:
            feedback = feedback.model_copy(update={
                "archived_stdout": projection_access.archived_stdout_hint(feedback.observation_id),
            })
        result = build_context_pack(
            case=case,
            scope=scope,
            context=case_context,
            network_view=network_context,
            ledger=ledger,
            capabilities=capabilities,
            budget=budget,
            budget_stage="VERIFICATION",
            epochs=epochs,
            findings=pairs,
            read_feedback=feedback,
            observations=committed_observations,
            relation_projection=projection,
            skill_catalog=skill_catalog,
            omitted_skills=omitted_skills,
            knowledge_slices=knowledge_slices,
            omitted_knowledge_slices=omitted_knowledge_slices,
            skill_feedback=(
                state_skills.take_feedback() if goal is None or take_skill_feedback else None
            ),
            retained_spans=projection_access.spans() if projection_access else (),
            discovery=(
                discovery if discovery is not None and discovery.scope == scope
                and discovery.context == case_context and discovery.network_view == network_context
                else None
            ),
            hypotheses={row.ref: row.finding_refs for row in state.hypotheses},
            focus=focus,
        )
        recent_paths = tuple(
            row for row in reversed(scoping_history) if row.goal.path_goal is not None
        )[:3]
        path = None
        if goal is None and recent_paths:
            previous = recent_paths[0]
            assert previous.goal.path_goal is not None
            path = reconstruct_path(previous.goal.path_goal, projection, current_path_evidence)
            path = path.model_copy(update={
                "case_revision": case.revision, "delegation_id": previous.delegation_id,
            })
        focused_devices = set(scope.observation_targets)
        visible_devices = sorted(
            inventory.devices, key=lambda name: (name not in focused_devices, name),
        )[:focus.max_items]
        per_device_platform = getattr(probe_gw, "_device_platforms", {})
        return result.model_copy(
            update={
                "question": case.task.question,
                "inventory_devices": tuple(visible_devices),
                "omitted_inventory_devices": len(inventory.devices) - len(visible_devices),
                "device_platforms": {
                    name: per_device_platform[name] for name in visible_devices
                    if case.task.can_read(name) and name in per_device_platform
                },
                "device_capabilities": {
                    name: {op: status.value for op, status in ops.items()
                           if op in case.task.allowed_operations - case.task.denied_operations}
                    for name, ops in inventory.device_capabilities.items()
                    if name in visible_devices and case.task.can_read(name)
                },
                "capability_probe_issues": {
                    name: capability_probe_issues[name] for name in visible_devices
                    if case.task.can_read(name) and name in capability_probe_issues
                },
                "finding_summary": tuple(
                    item
                    for item in result.finding_summary
                    if item.epoch_match is EpochMatch.MATCH and not item.unavailable_evidence_refs
                ),
                # L4-P1：持久认识状态随 Pack 投影，Agent 能看到跨轮假设/未知历史，
                # 不需要靠自己的 memory 重建“这条未知之前是否已解决”。
                "epistemic_state": state,
                "question_result": (
                    latest_question_result.model_copy(update={"requires_disposition": False})
                    if latest_question_result is not None
                    and latest_question_result.link.action_ref in acknowledged_question_results
                    else latest_question_result
                ) if goal is None else None,
                "authorized_investigation": {
                    "readable_devices": sorted(case.task.readable_devices - case.task.denied_read_devices),
                    "fault_attribution_exclusions": sorted(case.task.excluded_fault_targets),
                    "comparison_only_devices": sorted(
                        (case.task.readable_devices - case.task.denied_read_devices)
                        & case.task.excluded_fault_targets
                    ),
                    "scope_observation_targets": sorted(scope.observation_targets),
                    "scope_fault_search_targets": sorted(scope.fault_search_targets),
                    "allowed_operations": sorted(case.task.allowed_operations - case.task.denied_operations),
                } if goal is None else {},
                "path_result": path,
                "prior_path_goals": tuple(
                    row.goal.path_goal for row in recent_paths if row.goal.path_goal is not None
                ),
                "scoping_result": (
                    scoping_result.model_copy(update={
                        "relations": tuple(
                            row.relation for row in result.network_context.relevant_relations
                            if row.relation.relation_id in relation_refs
                            and row.applicability is RelationApplicability.CURRENT
                        ),
                        "discovered_objects": (),
                        "findings": initial_findings(scoping_result, result),
                        "evidence_refs": tuple(
                            row.evidence_id for row in result.evidence_summary
                            if row.evidence_id in scoping_result.evidence_refs and row.active
                            and row.epoch_match is EpochMatch.MATCH
                        ),
                        "path_result": None,
                        "span_refs": tuple(
                            ref for ref in scoping_result.span_refs
                            if any(row.span_id == ref for row in result.retained_spans)
                        ),
                    }) if goal is None and scoping_result else None
                ),
                "evidence_access_options": (
                    {"available": True, "raw_text_authorized": allow_model_raw_output,
                     "remaining": projection_access.remaining(),
                     "get_relation": True, "list_relations": True,
                     "reconstruct_path": True,
                     "get_reasoning_graph": goal is None} if projection_access else {}
                ),
            }
        )

    def initial_findings(result: ScopingResult, context: ContextPack) -> ScopingFindings | None:
        findings = result.findings
        if result.goal.mode != "INITIAL_SCOPE" or findings is None:
            return None
        observations = tuple(
            row.observation_id for row in context.observation_summary
            if row.observation_id in findings.observation_refs
            and row.status is ObservationStatus.SUCCEEDED and row.epochs == epochs
        )
        evidence = tuple(
            row.evidence_id for row in context.evidence_summary
            if row.evidence_id in findings.evidence_refs and row.active
            and row.epoch_match is EpochMatch.MATCH
        )
        relations = tuple(
            row.relation.relation_id for row in context.network_context.relevant_relations
            if row.relation.relation_id in findings.relation_refs
            and row.applicability is RelationApplicability.CURRENT
        )
        spans = tuple(
            row.span_id for row in context.retained_spans if row.span_id in findings.span_refs
        )
        if not (evidence or spans or relations):
            return None
        return findings.model_copy(update={
            "observation_refs": observations, "evidence_refs": evidence,
            "span_refs": spans, "relation_refs": relations, "candidates": (),
        })

    def decision_input(
        context: ContextPack,
        *,
        category: DiagnosisDecision = DiagnosisDecision.CONTINUE,
        state: EpistemicStateSummary | None = None,
        turn: DiagnosisTurn | None = None,
    ) -> DiagnosisDecisionInput:
        state = state if state is not None else context.epistemic_state
        proposal = turn.decision_proposal if turn else None
        active_evidence = {row.evidence_id for row in ledger.active_for_case(case.case_id)}
        decisive = decisive_finding_ids(context.finding_summary)
        available = {
            row.finding.finding_id: row.finding.assertion_truth.value
            for row in context.finding_summary
            if row.finding.finding_id in decisive
            and set(row.finding.evidence_refs) <= active_evidence
        }
        return build_decision_input(
            case_id=case.case_id,
            case_revision=case.revision,
            scope_revision=context.investigation_scope.revision,
            decision_category=category.value,
            evidence_version=evidence_version(
                epochs, ledger.active_for_case(case.case_id),
                (row.finding.finding_id for row in context.finding_summary),
            ),
            hypotheses=[row.model_dump(mode="json") for row in state.hypotheses],
            critical_unknowns=[
                row.model_dump(mode="json") | {"status": "STALE"}
                if row.status == "RESOLVED" and row.resolutions
                and (not row.resolutions[-1].finding_refs or not all(
                    available.get(ref) in {"TRUE", "FALSE"}
                    for ref in row.resolutions[-1].finding_refs
                )) else row.model_dump(mode="json")
                for row in state.critical_unknowns
            ],
            available_findings=available,
            available_evidence=frozenset(
                row.evidence_id for row in context.evidence_summary
                if row.active and row.epoch_match is EpochMatch.MATCH
            ),
            budget_used={key.value: value for key, value in budget.used.items()},
            budget_limits={key.value: value for key, value in budget.limits.items()},
            constraints=tuple(sorted(case.task.excluded_fault_targets)),
            selected_refs=frozenset(proposal.selected_hypotheses if proposal else ()),
            grounded_anchor_refs=frozenset(row.hypothesis_ref for row in proposal.anchors)
            if proposal else frozenset(),
            handled_conflicts=frozenset(row.finding_ref for row in proposal.contradictions)
            if proposal else frozenset(),
        )

    def prepare_read(
        proposal: DiagnosisReadProposal, context: ContextPack, hypothesis_refs: set[str],
        seconds: float, *, role: str = "diagnosis.general", task_ref: str | None = None,
    ) -> AdmittedDiagnosisRead:
        observations = InMemoryObservationStore()
        try:
            admitted = admit_diagnosis_read(
                case=case, proposal=proposal, context=context, hypothesis_refs=hypothesis_refs,
                budget=None, gateway=read_gateway(case, observations, role),
                observations=observations, remaining_seconds=seconds, read_evidence=read_evidence,
                active_evidence_ids=active_evidence_ids(), task_ref=task_ref,
            )
        except ContractViolation as exc:
            if isinstance(exc.__cause__, ValidationError):
                errors = exc.__cause__.errors(include_input=False, include_context=False, include_url=False)
                fields = "; ".join(
                    f"{'.'.join(map(str, row['loc'])) or 'parameters'}: {row['msg']}"
                    for row in errors[:4]
                )
                raise ContractViolation(f"{exc}: {fields}") from exc
            raise
        return bind_reusable_read(admitted, proposal.refresh_reason)

    def prepare_cli_read(
        proposal: CliReadProposal, context: ContextPack, hypothesis_refs: set[str],
        seconds: float, *, role: str = "diagnosis.general", task_ref: str | None = None,
    ) -> AdmittedDiagnosisRead:
        observations = InMemoryObservationStore()
        admitted = admit_cli_read(
            case=case, proposal=proposal, context=context, hypothesis_refs=hypothesis_refs,
            budget=None, gateway=read_gateway(case, observations, role),
            observations=observations, remaining_seconds=seconds, raw_reads=raw_reads,
            task_ref=task_ref,
        )
        return bind_reusable_read(admitted, proposal.refresh_reason)

    def committed_read_feedback(request: ReadRequest) -> ReadFeedback | None:
        key = diagnosis_read_key(request, epochs)
        previous = read_results.get(key)
        if previous is not None and reusable_read_feedback(previous, refresh_reason=None) is None:
            return None
        source = next((
            row for row in reversed(committed_observations)
            if row.request is not None
            and (previous is None or previous.observation_id == row.observation_id)
            and diagnosis_read_key(row.request, epochs) == key
            and row.status is ObservationStatus.SUCCEEDED and not row.truncated
            and (row.operation == READ_CLI or row.normalization_status not in {"FAILED", "UNSUPPORTED"})
            and row.raw_archive_status != "FAILED"
            and all(expected is None or row.payload.get(name) == expected
                    for name, expected in epochs.model_dump().items())
            and row.collected_at >= datetime.now(UTC) - timedelta(seconds=read_wall_time_seconds)
        ), None)
        if source is None or source.request is None:
            return None
        refs = tuple(row.evidence_id for row in ledger.active_for_case(case.case_id)
                     if row.observation_id == source.observation_id)
        if previous is not None and not set(previous.evidence_refs) <= set(refs):
            return None
        if not refs:
            return None
        if previous is not None:
            return previous
        return ReadFeedback(
            request=source.request,
            observation_id=source.observation_id,
            status=source.status,
            evidence_status=EvidenceReadStatus.ACQUIRED,
            evidence_refs=refs,
            truncated=False,
            adapter_calls=0,
            physical_reads=0,
            capture_scope=source.payload.get("capture_scope"),
        )

    def bind_reusable_read(
        admitted: AdmittedDiagnosisRead, refresh_reason: str | None,
    ) -> AdmittedDiagnosisRead:
        key = diagnosis_read_key(admitted.request, epochs)
        prior = read_results.get(key)
        if not refresh_reason and prior is not None and (
            prior.evidence_status is EvidenceReadStatus.UNSUPPORTED
            or prior.error_code == "DEVICE_OUTPUT_UNRECOGNISED"
        ):
            raise ContractViolation(
                f"DIAGNOSIS_READ_PREVIOUSLY_UNAVAILABLE: {prior.error_code or prior.evidence_status}; "
                "choose a different authorized observation or explain why the capability changed"
            )
        reusable = reusable_read_feedback(
            committed_read_feedback(admitted.request), refresh_reason=refresh_reason,
        )
        if reusable is not None:
            if (read_feedback is not None and read_feedback.reused
                and read_feedback.observation_id == reusable.observation_id):
                raise DiagnosisReadAlreadyObserved(reusable.evidence_refs)
            return replace(admitted, reused_from=reusable)
        if budget is not None and budget.available(BudgetResource.NETWORK_READ) <= 0:
            raise BudgetExceeded("NETWORK_READ_BUDGET_EXHAUSTED")
        return admitted

    def scoping_snapshot(
        goal: PathGoal | None, path: PathResult | None = None,
    ) -> tuple[object, ...]:
        if goal is not None and path is None:
            path = query_path(None, goal=goal, seconds=read_seconds())
        path_material = path.model_dump_json(exclude={
            "case_revision", "delegation_id", "states_examined",
        }) if path else None
        return (
            case.task.revision, scope.revision, case_context.revision, network_context.revision,
            epochs.config_epoch, epochs.state_epoch,
            tuple(row.observation_id for row in committed_observations),
            active_evidence_ids(), tuple(span.span_id for span in access.spans()) if access else (),
            tuple(ref for result in scoping_history for ref, _ in result_candidates(result)),
            path_material,
        )

    def require_current_read_context(
        tx: DomainTransaction, evidence_refs: tuple[str, ...],
    ) -> None:
        if (
            tx.scope(case.case_id) != scope
            or tx.context(case.case_id).revision != case_context.revision
        ):
            raise ContractViolation("DIAGNOSIS_READ_SCOPE_CHANGED")
        if evidence_refs and not set(evidence_refs) <= {
            row.evidence_id for row in tx.evidence(case.case_id)
        }:
            raise ContractViolation("DIAGNOSIS_READ_EVIDENCE_CHANGED")

    def accept_question_dispositions(
        turn: DiagnosisTurn, revision: int, context: ContextPack,
    ) -> tuple[list[dict[str, JsonValue]], list[str]]:
        result = context.question_result
        result_ref = result.link.action_ref if result is not None else None
        result_received = result_ref in delivered_question_results
        active_ref = result.link.question_ref if result is not None and result_received else None
        selected = {row.ref: row for row in context.epistemic_state.critical_unknowns}
        declared = {row.ref for row in turn.critical_unknowns} - selected.keys()
        relevant_results = []
        dispositions: list[dict[str, JsonValue]] = []
        pending_dispositions: list[dict[str, JsonValue]] = []
        seen: set[str] = set()
        terminal = frozenset(
            row.finding.finding_id for row in context.finding_summary
            if row.finding.assertion_truth in {TruthValue.TRUE, TruthValue.FALSE}
        )
        for item in turn.question_dispositions:
            ref = item.question_ref or active_ref
            if ref is None and len(declared) == 1 and item.outcome in {"OPEN", "ANSWERED"}:
                ref = next(iter(declared))
            if ref is None or (ref not in selected and ref not in declared) or ref in seen:
                raise ContractViolation(
                    f"INVALID_QUESTION_DISPOSITION_REF: {ref}; only use a committed GDA question "
                    f"ref from epistemic_state.critical_unknowns ({', '.join(sorted(selected)) or 'none'}) "
                    "or declare the matching question in this turn"
                )
            seen.add(ref)
            related = pending_question_results.get(ref, result if ref == active_ref else None)
            if related is None and ref in selected:
                related = selected[ref].latest_investigation
            related_ref = related.link.action_ref if related is not None else None
            related_received = related_ref in delivered_question_results
            if item.outcome in {"NO_CHANGE", "NOT_APPLICABLE"} and not related_received:
                raise ContractViolation(
                    f"QUESTION_DISPOSITION_REQUIRES_DELIVERED_RESULT: {ref}; "
                    "only use 'NO_CHANGE' or 'NOT_APPLICABLE' for a delivered question_result, "
                    "otherwise omit unchanged questions or use 'OPEN'/'DROPPED'"
                )
            if (
                item.outcome == "ANSWERED" and related is not None
                and (related.outcome == "REJECTED" or related.status in {
                    "ERROR", "UNSUPPORTED", "FAILED", "TIMED_OUT",
                })
            ):
                detail_err = f", error={related.error_code}" if related.error_code else ""
                raise ContractViolation(
                    f"QUESTION_RESULT_CANNOT_SUPPORT_ANSWER: {ref}; "
                    f"latest result had outcome={related.outcome}, status={related.status}{detail_err}; "
                    "use outcome='OPEN', 'NO_CHANGE', 'NOT_APPLICABLE', or 'DROPPED' instead of 'ANSWERED'"
                )
            direct = direct_answer_basis(selected.get(ref), item.basis_refs)
            grounds: list[str] = [direct[0]] if direct else []
            covered = direct[1] if direct else set()
            for basis in item.basis_refs:
                if basis in covered:
                    continue
                if basis.startswith("obs:"):
                    ev_candidates = [
                        row.evidence_id for row in context.evidence_summary
                        if row.observation_id == basis and row.evidence_id in delivered_question_basis
                        and question_basis_is_current(row.evidence_id, terminal)
                    ]
                    span_candidates = [
                        span.span_id for span in access.spans()
                        if span.observation_id == basis and span.span_id in delivered_question_basis
                        and question_basis_is_current(span.span_id, terminal, verify_span=True)
                    ] if access is not None else []
                    receipt_candidates = (
                        list(access.delivered_answer_receipts(basis))
                        if access is not None else []
                    )
                    candidates = list(dict.fromkeys((*ev_candidates, *span_candidates, *receipt_candidates)))
                    if len(candidates) == 1:
                        grounds.append(candidates[0])
                        continue
                    if len(candidates) > 1:
                        raise ContractViolation(
                            f"INVALID_QUESTION_ANSWER_BASIS: {basis} resolves to multiple "
                            "delivered current references; cite the specific applicable ref(s): "
                            + ", ".join(candidates[:8])
                        )
                    known_obs = any(
                        row.observation_id == basis for row in committed_observations
                    ) or any(row.observation_id == basis for row in context.observation_summary)
                    detail = (
                        "observation is archived/stale/unauthorized or has no delivered evidence/window"
                        if known_obs else "unknown observation_id"
                    )
                    raise ContractViolation(
                        f"INVALID_QUESTION_ANSWER_BASIS: {basis} ({detail}). Cite an active "
                        "delivered Evidence ID, substantive receipt_id/span_id, or current Finding ID."
                    )
                if access is not None and (receipts := access.delivered_answer_receipts(basis)):
                    grounds.extend(receipts)
                    continue
                if (
                    result is not None and result_received and question_report is not None
                    and basis in result.assessment_refs
                    and (completed := completed_assessments.get(question_report.goal_id)) is not None
                    and (assessment := completed[0].assessment_projection(completed[1])) is not None
                    and assessment.status in {"SUPPORTED", "REFUTED"}
                    and basis in assessment.basis_assessment_refs
                ):
                    admitted = next(
                        (row.proposal for row in question_report.accepted_assessments
                         if row.assessment_id == basis), None,
                    )
                    if admitted is not None:
                        sources = (*admitted.evidence_refs, *admitted.finding_refs, *admitted.span_refs)
                        if sources and all(
                            source in delivered_question_basis
                            and question_basis_is_current(source, terminal, verify_span=True)
                            for source in sources
                        ):
                            grounds.extend(sources)
                            continue
                if (
                    basis.startswith("assess:") or basis not in delivered_question_basis
                    or not question_basis_is_current(basis, terminal, verify_span=True)
                ):
                    valid_examples = [
                        *[
                            row.evidence_id for row in context.evidence_summary
                            if row.evidence_id in delivered_question_basis
                            and question_basis_is_current(row.evidence_id, terminal)
                        ][:4],
                        *sorted(terminal)[:2],
                    ]
                    hint = (
                        f" Valid delivered refs: {', '.join(valid_examples)}."
                        if valid_examples else ""
                    )
                    raise ContractViolation(
                        f"INVALID_QUESTION_ANSWER_BASIS: {basis}. Cite the active Evidence ID "
                        "from the delivered fact, the receipt_id/span_id of a substantive raw window, "
                        "or the direct report basis_ref for this question. A failed or "
                        "unsupported read supplies a limitation. Keep the question OPEN "
                        f"when the fact is still missing.{hint}"
                    )
                grounds.append(basis)
            data = item.model_dump(mode="json", exclude_none=True)
            data.update(question_ref=ref, basis_refs=list(dict.fromkeys(grounds)))
            if grounds != list(item.basis_refs):
                data["cited_refs"] = list(item.basis_refs)
            if ref in declared:
                pending_dispositions.append(data)
            else:
                dispositions.append(data)
            if related_received and related_ref is not None:
                relevant_results.append(related_ref)
        return [*dispositions, *pending_dispositions], relevant_results

    def read_identity(
        request: DiagnosisReadProposal | CliReadProposal,
    ) -> dict[str, JsonValue]:
        device = request.device.upper()
        if isinstance(request, CliReadProposal):
            return {"device": device, "command": request.command.strip()}
        return {
            "device": device, "operation": request.operation,
            "scope": request.scope.model_dump(mode="json"), "args": request.args,
        }

    def stall_scope() -> str:
        return dumps([case.task.revision, epochs.config_epoch, epochs.state_epoch])

    def stall_key(identity: dict[str, JsonValue]) -> tuple[str, str]:
        return stall_scope(), dumps(identity, sort_keys=True)

    def activity_devices(identity: dict[str, JsonValue]) -> tuple[str, ...]:
        ids = identity.get("observation_ids")
        device = identity.get("device")
        return (device,) if isinstance(device, str) else tuple(sorted({
            obs.device for obs in committed_observations if isinstance(ids, list)
            and obs.observation_id in ids
        }))

    def note_stall(identity: dict[str, JsonValue], reason: str) -> dict[str, JsonValue]:
        nonlocal stalled_devices, consecutive_stalls
        devices = activity_devices(identity)
        consecutive_stalls = consecutive_stalls + 1 if devices == stalled_devices else 1
        stalled_devices = devices
        record = stalled_actions.setdefault(
            stall_key(identity), {"request": identity, "reason": reason},
        )
        trace.append("diagnosis_investigation_stalled", {
            **record, "devices": list(devices), "consecutive_stalls": consecutive_stalls,
        })
        return record

    def stall_alternatives() -> list[str]:
        if consecutive_stalls < 2 or not stalled_devices:
            return []
        return sorted(
            (case.task.readable_devices & scope.observation_targets) - set(stalled_devices),
        )

    def stall_guidance() -> str:
        if stall_alternatives():
            return (
                "Stop retrying these devices. Switch to an authorized alternative on the "
                "investigated path, such as an evidence-backed next hop. If none is relevant, "
                "report the gap and use ABSTAIN when it blocks the diagnosis."
            )
        return (
            "Do not retry the listed actions. Use a different authorized device or a new read, "
            "search term, or archive window that can answer the remaining question. "
            "If evidence identifies a next hop outside the current scope, propose a scope revision."
        )

    def review_turn(
        turn: DiagnosisProposal, revision: int, required_stop: str | None
    ) -> JsonValue | None:
        nonlocal approved_turn, pending_verification, case, epistemic, formal_result
        nonlocal question_action, latest_question_result
        nonlocal decision_conflict, pending_read, pending_cli_read, pending_skill_load, pending_access, pending_scoping
        nonlocal budget_revision
        context = pack()
        if isinstance(turn.action, (ConcludeAction, VerifyOpenAction, VerifyFormalAction, DelegateScopingAction)):
            if model_snapshot is None:
                raise RuntimeError("Missing model input snapshot")
            current = decision_input(context)
            authoritative_revision = case.revision
            if store is not None:
                with store.transaction(write=False) as tx:
                    authoritative_revision = tx.get(case.case_id).revision
            for field, proposed, actual in (
                ("CASE_REVISION", model_snapshot[0], authoritative_revision),
                ("SCOPE_REVISION", model_snapshot[1], scope.revision),
                ("EVIDENCE_VERSION", model_snapshot[2], current.evidence_version),
            ):
                if proposed != actual:
                    if field == "CASE_REVISION":
                        decision_conflict = True
                    reason = f"DECISION_{field}_MISMATCH"
                    trace.append("diagnosis_turn_rejected", {
                        "diagnosis_revision": revision, "next_action": turn.next_action.value,
                        "reason": reason,
                    })
                    return {"stage": "HOST_ADMISSION", "code": reason, "reason": reason}
        try:
            pending_dispositions, disposition_result_refs = accept_question_dispositions(
                turn, revision, context,
            )
        except ContractViolation as exc:
            reason = str(exc)
            feedback = {
                "stage": "HOST_ADMISSION", "code": reason.partition(":")[0],
                "field_path": "question_dispositions", "reason": reason,
            }
            trace.append("diagnosis_turn_rejected", {
                "diagnosis_revision": revision, "next_action": turn.next_action.value,
                "reason": reason, "admission_issue": feedback,
            })
            return feedback
        turn = turn.model_copy(update={"question_dispositions": ()})
        context = pack()
        if model_context is not None:
            turn = _bind_interpretation_evidence_refs(turn, context, model_context, access)
        previous_snapshots = {
            item.ref: item
            for item in (
                track.current for track in epistemic._hypotheses.values() if track.history
            )
        }
        try:
            claim_material = shared_claim_material(context)
            turn = _bind_hypothesis_updates(
                turn, previous_snapshots, context, general_basis & delivered_question_basis,
                claim_material=claim_material, delivered_claims=delivered_claims,
            )
            if isinstance(turn.action, (VerifyOpenAction, VerifyFormalAction)):
                action = turn.action
                assert model_context is not None
                proposal_context = model_context
                known = {row.ref for row in proposal_context.epistemic_state.hypotheses} | {
                    row.ref for row in turn.hypotheses
                }
                if invalid := set(action.hypothesis_refs) - known:
                    raise ContractViolation(
                        "UNKNOWN_VERIFICATION_HYPOTHESIS: " + ", ".join(sorted(invalid))
                    )
                unknowns = {
                    row.ref for row in proposal_context.epistemic_state.critical_unknowns
                    if row.status == "OPEN" and row.disposition != "DROPPED"
                } | {row.ref for row in turn.critical_unknowns}
                if action.question_ref is not None and action.question_ref not in unknowns:
                    raise ContractViolation(f"UNKNOWN_VERIFICATION_QUESTION: {action.question_ref}")
                evidence = tuple(row.evidence_id for row in proposal_context.evidence_summary
                                 if row.active and row.epoch_match is EpochMatch.MATCH)
                call = VerificationCall(
                    goal=VerificationGoalProposal(
                        question=action.question, purpose=action.purpose,
                        **({"expected_decision_impact": action.expected_decision_impact}
                           if isinstance(action, VerifyOpenAction) else {}),
                        hypothesis_refs=action.hypothesis_refs,
                        assessment_scope=action.assessment_scope,
                        causal_scope=action.causal_scope,
                        parent_goal_ref=action.parent_goal_ref,
                        critical_unknown_refs=(action.question_ref,) if action.question_ref else (),
                        evidence_refs=evidence,
                        finding_refs=tuple(
                            row.finding.finding_id for row in proposal_context.finding_summary
                        ),
                        span_refs=tuple(row.span_id for row in proposal_context.retained_spans[:8]),
                    ),
                    requested_operation=(
                        action.requested_operation
                        if isinstance(action, VerifyFormalAction) else None
                    ),
                    targets=action.targets,
                )
                call = _bind_delivered_route_input(
                    call, evidence, delivered_question_basis, case, scope, ledger, epochs,
                )
                turn = turn.model_copy(update={"bound_verification_call": call})
            if isinstance(turn.action, ConcludeAction):
                assert model_snapshot is not None
                turn = turn.model_copy(update={"decision_proposal": turn.action.to_decision_proposal(
                    case_revision=model_snapshot[0], scope_revision=model_snapshot[1],
                    evidence_version=model_snapshot[2],
                )})
        except (ContractViolation, ValidationError) as exc:
            reason = (
                str(exc) if isinstance(exc, ContractViolation)
                else ("INVALID_ACTION_CONTEXT: unable to bind the requested action"
                      if isinstance(turn.action, (VerifyOpenAction, VerifyFormalAction))
                      else "INVALID_HYPOTHESIS_UPDATE: use compatible fields and evidence references")
            )
            feedback = {
                "stage": "HOST_ADMISSION", "code": reason.partition(":")[0],
                "field_path": {
                    "UNKNOWN_VERIFICATION_QUESTION": "action.question_ref",
                    "UNKNOWN_VERIFICATION_HYPOTHESIS": "action.hypothesis_refs",
                }.get(reason.partition(":")[0], "hypotheses"),
                "reason": reason, "committed": False,
                "committed_hypothesis_refs": _sorted_json_list(previous_snapshots),
                **(exc.feedback if isinstance(exc, _HypothesisUpdateViolation) else {}),
            }
            trace.append("diagnosis_turn_rejected", {
                "diagnosis_revision": revision, "next_action": turn.next_action.value,
                "reason": reason, "admission_issue": feedback,
            })
            return feedback
        # Phase 2：把**当前轮**假设的 E-C-H 引用在带完整 Ledger 的准入侧聚合，
        # 供 `_review_turn` 做确定性消费（非独立性校验）。这与打包器对
        # `approved_turn` 的投影互补：打包器投影的是上一轮已受理假设，这里
        # 消费的是正在被审查的这一轮。
        current_lineage: tuple[HypothesisLineage, ...] = ()
        if any(hypothesis.finding_refs for hypothesis in turn.hypotheses):
            current_lineage = aggregate_hypothesis_lineage(
                {hypothesis.ref: hypothesis.finding_refs for hypothesis in turn.hypotheses},
                tuple(
                    FindingSummary(
                        claim=claim,
                        finding=finding,
                        epoch_match=EpochMatch.MATCH,
                    )
                    for claim, finding in current_pairs()
                ),
                tuple(ledger.active_for_case(case.case_id)),
            )
        verdict = _review_turn(
            turn,
            context=context,
            task=case.task,
            known_hypotheses=known_hypotheses,
            revision=revision,
            required_stop=required_stop,
            hypothesis_lineage=current_lineage,
            finding_claims={
                finding.finding_id: dumps(claim.model_dump(mode="json"), sort_keys=True)
                for claim, finding in current_pairs()
            },
        )
        if verdict is None:
            verdict = _span_reference_verdict(turn, context, access, model_context)
        if verdict is None:
            k_refs = {ref for item in turn.hypotheses for ref in item.knowledge_refs}
            k_refs.update(
                ref for item in turn.candidate_interpretations for ref in item.knowledge_refs
            )
            if any(skill_state.resolve_knowledge_ref(ref) is None for ref in k_refs):
                reason = "INVALID_KNOWLEDGE_REFERENCE"
                verdict = _AdmissionVerdict(reason=reason, feedback=reason)
        if verdict is None and turn.candidate_interpretations:
            declared_hyps = known_hypotheses | {item.ref for item in turn.hypotheses}
            declared_interps = set(epistemic.interpretation_refs) | {
                item.ref for item in turn.candidate_interpretations
            }
            for interp in turn.candidate_interpretations:
                if any(href not in declared_hyps for href in interp.hypothesis_refs):
                    reason = "UNKNOWN_INTERPRETATION_HYPOTHESIS_REF"
                    verdict = _AdmissionVerdict(reason=reason, feedback=reason)
                    break
                if any(dep not in declared_interps for dep in interp.depends_on_interpretations):
                    reason = "INVALID_INTERPRETATION_REFERENCE"
                    verdict = _AdmissionVerdict(reason=reason, feedback=reason)
                    break
            if verdict is None:
                # Reject cyclic candidate interpretation dependencies (DFS)
                deps_map: dict[str, tuple[str, ...]] = {
                    row["ref"]: tuple(row["depends_on_interpretations"])
                    for row in epistemic.interpretations()
                }
                for interp in turn.candidate_interpretations:
                    deps_map[interp.ref] = tuple(interp.depends_on_interpretations)
                visiting: set[str] = set()
                visited: set[str] = set()

                def _has_cycle(node: str) -> bool:
                    if node in visiting:
                        return True
                    if node in visited:
                        return False
                    visiting.add(node)
                    for nxt in deps_map.get(node, ()):
                        if _has_cycle(nxt):
                            return True
                    visiting.remove(node)
                    visited.add(node)
                    return False

                if any(_has_cycle(node) for node in deps_map):
                    reason = "CYCLIC_INTERPRETATION_DEPENDENCY"
                    verdict = _AdmissionVerdict(reason=reason, feedback=reason)
        action = turn.action
        activity = None
        if isinstance(action, (ReadCliDiagnosisAction, ReadNetworkDiagnosisAction)):
            activity = read_identity(action.request)
        elif isinstance(action, InspectEvidenceDiagnosisAction) and isinstance(
            action.request.root, SearchEvidenceAction,
        ):
            activity = action.request.root.model_dump(mode="json", exclude_none=True)
        if verdict is None and isinstance(action, InspectEvidenceDiagnosisAction) and access is None:
            reason = "EVIDENCE_ACCESS_UNAVAILABLE"
            verdict = _AdmissionVerdict(reason=reason, feedback=reason)
        if verdict is None:
            turn = turn.model_copy(update={
                field: tuple(item.model_copy(update={
                    "knowledge_refs": tuple(
                        skill_state.resolve_knowledge_ref(ref) or ref
                        for ref in item.knowledge_refs
                    ),
                }) for item in getattr(turn, field))
                for field in ("hypotheses", "candidate_interpretations")
            })
        payload = turn.model_dump(
            mode="json",
            exclude={"action"} if isinstance(action, InspectEvidenceDiagnosisAction) else set(),
        )
        if isinstance(action, InspectEvidenceDiagnosisAction):
            payload["action"] = {"kind": action.kind, "operation": action.request.operation}
        payload.update(
            diagnosis_revision=revision, scope_revision=context.investigation_scope.revision,
            question_schema_version=3,
        )
        payload.update(decision=turn.decision.value, next_action=turn.next_action.value)
        proposal = turn.decision_proposal
        projected = deepcopy(epistemic)
        candidate_result = None
        admitted_read = None
        link = None
        open_path_questions: list[dict[str, JsonValue]] = []
        if verdict is None:
            try:
                if activity is not None and stall_key(activity) in stalled_actions:
                    raise ContractViolation("INVESTIGATION_ACTION_ALREADY_STALLED")
                if activity is not None and stall_alternatives():
                    targets = activity_devices(activity)
                    if targets and set(targets) <= set(stalled_devices):
                        raise ContractViolation("INVESTIGATION_SWITCH_DEVICE_REQUIRED")
                projected.record_turn(turn, revision=revision)
                if pending_dispositions:
                    projected.record_question_dispositions(pending_dispositions, revision)
                    payload["question_dispositions"] = pending_dispositions
                state = projected.summary()
                if isinstance(action, (VerifyOpenAction, VerifyFormalAction, DelegateScopingAction)):
                    if action.question_ref is not None:
                        link = projected.link_question(action.question_ref, revision, turn.next_action.value)
                        payload["question_action"] = link.model_dump(mode="json")
                for hyp in turn.hypotheses:
                    associated = {
                        row.ref for row in state.critical_unknowns if hyp.ref in row.hypothesis_refs
                    }
                    if not set(hyp.necessary_unknown_refs) <= associated:
                        raise ContractViolation(f"INVALID_NECESSARY_UNKNOWN_REFERENCE: {hyp.ref}")
                if isinstance(action, ReadNetworkDiagnosisAction):
                    admitted_read = prepare_read(
                        action.request, context, set(projected.hypothesis_refs), read_seconds(),
                    )
                if isinstance(action, ReadCliDiagnosisAction):
                    admitted_read = prepare_cli_read(
                        action.request, context, set(projected.hypothesis_refs), read_seconds(),
                    )
                if isinstance(action, DelegateScopingAction):
                    goal = ScopingGoal(
                        **action.goal.model_dump(), expected_result=action.goal.objective,
                        hypothesis_refs=tuple(sorted(projected.hypothesis_refs))[:4],
                    )
                    goal = goal.model_copy(update={"path_goal": derive_path_goal(goal)})
                    scoped_refs = structural_projection(current_pairs()).groups
                    visible_observations = {
                        row.observation_id for row in committed_observations
                        if permits_relation_source(row)
                    }
                    validate_scoping_goal(
                        goal, case.task, projected.hypothesis_refs,
                        visible_observations,
                        {row.source.record_ref for group in scoped_refs for row in group.rows},
                        {
                            ref for ref in goal.evidence_refs
                            if (record := ledger.get(ref)) is not None
                            and record.case_id == case.case_id
                            and record.observation_id in visible_observations
                        },
                        access,
                    )
                    if read_seconds() <= 0:
                        raise ContractViolation("SCOPING_DEADLINE")
                    remaining = model_calls_remaining()
                    if remaining is not None and remaining < 2:
                        raise ContractViolation("SCOPING_REQUIRES_DIAGNOSIS_FOLLOW_UP")
                    previous_snapshot = previous_delegations.get(scoping_goal_key(goal))
                    if (
                        previous_snapshot is not None
                        and previous_snapshot == scoping_snapshot(goal.path_goal)
                    ):
                        raise ContractViolation("SCOPING_GOAL_ALREADY_INVESTIGATED")
                    payload["scoping_delegation_id"] = f"scoping:{case.case_id}:{case.revision + 1}"
                    payload["parent_action_id"] = f"diagnosis:{revision}"
                if proposal is not None:
                    current_input = decision_input(context)
                    if proposal.case_revision != case.revision:
                        raise ContractViolation("DECISION_CASE_REVISION_MISMATCH")
                    if proposal.scope_revision != scope.revision:
                        raise ContractViolation("DECISION_SCOPE_REVISION_MISMATCH")
                    if proposal.evidence_version != current_input.evidence_version:
                        raise ContractViolation("DECISION_EVIDENCE_VERSION_MISMATCH")
                    if not set(proposal.selected_hypotheses) <= {
                        row.ref for row in state.hypotheses
                    }:
                        raise ContractViolation("UNKNOWN_SELECTED_HYPOTHESIS")
                    if not set(proposal.blocking_unknown_refs) <= {
                        row.ref for row in state.critical_unknowns if row.status == "OPEN"
                    }:
                        raise ContractViolation("UNKNOWN_BLOCKING_PRECONDITION")
                if turn.decision is DiagnosisDecision.CONCLUDE:
                    assert proposal is not None
                    if SymptomType.REACHABILITY_FAILURE in symptom_types:
                        selected = set(proposal.selected_hypotheses)
                        other_devices = set(context.inventory_devices) - {
                            anchor.device.upper() for anchor in proposal.anchors
                        }
                        open_path_questions = [
                            {
                                "ref": row.ref, "question": row.question,
                                "target_objects": list[JsonValue](row.target_objects),
                            }
                            for row in state.critical_unknowns
                            if row.disposition == "OPEN" and row.status != "RESOLVED"
                            and selected.intersection(row.hypothesis_refs)
                            and other_devices.intersection(obj.upper() for obj in row.target_objects)
                        ]
                        if open_path_questions:
                            raise ContractViolation("REACHABILITY_PATH_QUESTIONS_OPEN")
                    ready = decision_input(
                        context, category=turn.decision, state=state, turn=turn,
                    )
                    claim_evidence = {
                        basis for hypothesis in state.hypotheses
                        for binding in (*hypothesis.supports, *hypothesis.conflicts)
                        for ref in binding.basis_ids if ref in delivered_claims
                        for basis in claim_material.get(ref, ())
                    }
                    candidate_result = admit_conclusion(
                        case, turn, context, state, ready,
                        {
                            row.evidence_id: row for row in ledger.active_for_case(case.case_id)
                            if row.fact.get("kind") != "raw_cli"
                            or row.evidence_id in delivered_question_basis | claim_evidence
                        },
                        {row.observation_id: row for row in committed_observations},
                    )
                    if validate_conclusion is not None:
                        validate_conclusion(candidate_result)
                    payload["proposal"] = proposal.model_dump(mode="json")
                    payload["host_checks"] = [
                        check.model_dump(mode="json") for check in ready.checks
                    ]
                    payload["host_admission"] = candidate_result.host_admission
                    completed = case.advance(CaseStatus.COMPLETED, result=candidate_result)

                    def validate_snapshot(tx: DomainTransaction) -> None:
                        persist_material(tx, case.case_id, InMemoryObservationStore(), ledger)
                        snapshot = evidence_version(
                            epochs, tx.evidence(case.case_id),
                            (row.finding.finding_id for row in context.finding_summary),
                        )
                        if snapshot != ready.evidence_version:
                            raise ContractViolation("DECISION_EVIDENCE_CHANGED")

                    trace.append("diagnosis_turn", payload, completion=completed,
                                 commit=validate_snapshot)
                    case, formal_result = completed, candidate_result
                elif turn.decision is DiagnosisDecision.CONTINUE:
                    successor = case.advance(CaseStatus.RUNNING)
                    def commit_turn(tx: DomainTransaction) -> None:
                        tx.replace(successor, case.revision)
                        if admitted_read is not None:
                            evidence_refs = (
                                action.request.evidence_refs
                                if isinstance(action, ReadNetworkDiagnosisAction) else ()
                            )
                            require_current_read_context(tx, evidence_refs)
                            if admitted_read.reused_from is None:
                                budget.reserve(admitted_read.lease, {BudgetResource.NETWORK_READ: 1})
                        persist_budget(tx)

                    if admitted_read is not None:
                        payload.update(
                            case_revision=successor.revision,
                            read_request_id=admitted_read.request.request_id,
                            read_role="diagnosis.general",
                        )
                    if isinstance(action, DelegateScopingAction):
                        payload["case_revision"] = successor.revision
                    budget_before_commit = deepcopy(budget)
                    previous_budget_revision = budget_revision
                    try:
                        if admitted_read is not None and admitted_read.reused_from is None and store is None:
                            budget.reserve(admitted_read.lease, {BudgetResource.NETWORK_READ: 1})
                        trace.append("diagnosis_turn", payload, commit=commit_turn)
                    except Exception:
                        budget.__dict__.update(deepcopy(budget_before_commit.__dict__))
                        budget_revision = previous_budget_revision
                        raise
                    case = successor
                    if admitted_read is not None and isinstance(action, ReadNetworkDiagnosisAction):
                        pending_read = (action.request, admitted_read)
                    if admitted_read is not None and isinstance(action, ReadCliDiagnosisAction):
                        pending_cli_read = (action.request, admitted_read)
                    if isinstance(action, DelegateScopingAction):
                        pending_scoping = (
                            goal, successor.revision, f"diagnosis:{revision}",
                        )
                else:
                    trace.append("diagnosis_turn", payload, commit=persist_budget)
            except (
                BudgetExceeded, ContractViolation, PermissionDenied, UnsupportedCapability,
            ) as exc:
                if admitted_read is not None and admitted_read.lease in budget.reservations:
                    # A failure while journaling admission must never dispatch this read.
                    raise
                reason = str(exc)
                cli_issue = _cli_admission_issue(exc)
                if cli_issue is not None:
                    reason = str(cli_issue["reason"])
                elif isinstance(action, (ReadNetworkDiagnosisAction, ReadCliDiagnosisAction)) and isinstance(
                    exc, (PermissionDenied, UnsupportedCapability),
                ):
                    code = ("UNSUPPORTED_OPERATION" if isinstance(exc, UnsupportedCapability)
                            else "READ_NOT_AUTHORIZED")
                    reason = f"{code}: {reason}"
                if reason.startswith("SQLite domain constraint failed"):
                    raise
                if reason.startswith("CASE_REVISION_CONFLICT"):
                    decision_conflict = True
                if verdict is None:
                    feedback: dict[str, JsonValue] = {
                        "stage": "HOST_ADMISSION",
                        "code": reason.partition(":")[0],
                        "reason": reason,
                        "selected_hypotheses": list(proposal.selected_hypotheses) if proposal else [],
                    }
                    if cli_issue is not None:
                        feedback.update(cli_issue)
                    if activity is not None and feedback["code"] in {
                        "READ_NOT_AUTHORIZED", "PERMISSION_DENIED",
                        "INVESTIGATION_ACTION_ALREADY_STALLED",
                    }:
                        feedback["stalled_action"] = note_stall(
                            activity, reason.partition(":")[0],
                        )
                        feedback["next_step"] = stall_guidance()
                    if feedback["code"] == "INVESTIGATION_SWITCH_DEVICE_REQUIRED":
                        feedback["alternative_targets"] = list[JsonValue](stall_alternatives())
                        feedback["next_step"] = stall_guidance()
                    if feedback["code"] == "REACHABILITY_PATH_QUESTIONS_OPEN":
                        feedback["open_path_questions"] = list[JsonValue](open_path_questions)
                        feedback["next_step"] = (
                            "Investigate the listed path targets and resolve the questions with "
                            "current evidence. If a target is outside the material path, explain "
                            "its disposition. Use ABSTAIN if a material path gap remains."
                        )
                    if isinstance(action, ConcludeAction) and proposal is not None:
                        feedback["current_support"] = {
                            item.ref: list(item.supported_findings) for item in turn.hypotheses
                            if item.ref in proposal.selected_hypotheses
                        }
                        obligation = {
                            "C1_INCOMPLETE_CAUSAL_BASIS": (
                                "The selected explanation still lacks a complete causal basis "
                                "for the reported symptoms."
                            ),
                            "C3_POLICY_EVALUATION_REQUIRED": (
                                "The selected explanation still needs evidence of how the "
                                "applicable policy treated the observed input."
                            ),
                            "C1_POLICY_INPUT_UNVERIFIED": (
                                "Policy contribution is still unverified: the applicable rule, "
                                "its binding, and the actual input are not all established."
                            ),
                            "C1_NECESSARY_UNKNOWN_OPEN": (
                                "A named necessary unknown for the selected explanation remains open."
                            ),
                            "DECISION_RELEVANCE_UNASSESSED": (
                                "Open questions attached to the selected explanation still need "
                                "a judgment before concluding."
                            ),
                        }.get(feedback["code"])
                        if obligation is not None:
                            feedback["remaining_obligation"] = obligation
                            if feedback["code"] in {"C1_NECESSARY_UNKNOWN_OPEN", "DECISION_RELEVANCE_UNASSESSED"}:
                                selected_set = set(proposal.selected_hypotheses)
                                feedback["blocking_unknowns"] = [
                                    {
                                        "ref": row.ref,
                                        "question": row.question,
                                        "status": row.status,
                                        "disposition": row.disposition,
                                        "hypothesis_refs": list(row.hypothesis_refs),
                                        "blocked_reason": row.blocked_reason,
                                    }
                                    for row in state.critical_unknowns
                                    if row.status != "RESOLVED" and (
                                        row.ref in {
                                            req for hyp in state.hypotheses
                                            if hyp.ref in selected_set
                                            for req in hyp.necessary_unknown_refs
                                        }
                                        or (
                                            feedback["code"] == "DECISION_RELEVANCE_UNASSESSED"
                                            and row.disposition == "OPEN"
                                            and bool(selected_set.intersection(row.hypothesis_refs))
                                        )
                                    )
                                ]
                            local_devices = {anchor.device for anchor in proposal.anchors}
                            reusable = decisive_finding_ids(context.finding_summary)
                            feedback["reusable_findings"] = [
                                {
                                    "finding_id": item.finding.finding_id,
                                    "predicate": item.claim.predicate.value,
                                    "subject": item.claim.subject.model_dump(mode="json"),
                                    "truth": item.finding.predicate_truth.value,
                                }
                                for item in context.finding_summary
                                if item.finding.finding_id in reusable
                                and item.claim.scope.device in local_devices
                            ][:8]
                    if isinstance(exc, DiagnosisReadAlreadyObserved):
                        visible = {
                            row.evidence_id: row for row in context.evidence_summary
                            if row.active and row.epoch_match is not EpochMatch.MISMATCH
                        }
                        rows = [visible[ref] for ref in exc.evidence_refs if ref in visible]
                        if rows:
                            feedback["existing_observation_id"] = rows[0].observation_id
                        feedback["existing_evidence"] = [
                            {"evidence_id": row.evidence_id, "observation_id": row.observation_id}
                            for row in rows[:4]
                        ]
                        feedback["new_observation"] = False
                        feedback["next_step"] = (
                            "Use the existing Evidence Pool observation through INSPECT_EVIDENCE, "
                            "or investigate a different material gap."
                        )
                    verdict = _AdmissionVerdict(reason=reason, feedback=feedback)
        if verdict is not None:
            if verdict.rejected_fault_targets or verdict.constraints:
                payload["rejected_hypothesis_refs"] = list(verdict.rejected_hypothesis_refs)
                payload["rejected_fault_targets"] = list(verdict.rejected_fault_targets)
                payload["constraints"] = list(verdict.constraints)
            if isinstance(verdict.feedback, dict):
                payload["admission_issue"] = verdict.feedback
            payload["reason"] = verdict.reason
            rejected_result = None
            if link is not None:
                rejected_result = QuestionInvestigationResult(
                    link=link, outcome="REJECTED", status="ADMISSION_REJECTED",
                    error_code=verdict.reason.partition(":")[0],
                )
                payload["question_result"] = rejected_result.model_dump(mode="json")
            trace.append("diagnosis_turn_rejected", payload)
            if rejected_result is not None and any(
                row.question_id == rejected_result.link.question_id
                for row in context.epistemic_state.critical_unknowns
            ):
                latest_question_result = rejected_result
            return verdict.feedback
        acknowledged_question_results.update(disposition_result_refs)
        for ref, pending in tuple(pending_question_results.items()):
            if pending.link.action_ref in acknowledged_question_results:
                del pending_question_results[ref]
        known_hypotheses.update(hypothesis.ref for hypothesis in turn.hypotheses)
        for hypothesis in turn.hypotheses:
            if hypothesis.knowledge_refs:
                skill_state.bind_hypothesis_knowledge(hypothesis.ref, hypothesis.knowledge_refs)
        approved_turn = turn
        question_action = link
        latest_question_result = None
        pending_verification = (turn, revision) if turn.verify_call is not None else None
        pending_access = action.request if isinstance(action, InspectEvidenceDiagnosisAction) else None
        pending_skill_load = action.request if isinstance(action, LoadSkillDiagnosisAction) else None
        # L4-P1：受理即写入持久认识状态（假设快照 + 关键未知生命周期）。
        epistemic = projected
        return None

    def trusted_context(context: ContextPack) -> set[tuple[str, str]]:
        return {
            ("object", dumps([
                item.subject_key, item.fact, item.coverage.model_dump(mode="json"),
                item.version.config_epoch, item.version.state_epoch,
            ], sort_keys=True))
            for item in context.evidence_summary
            if item.active and item.epoch_match is EpochMatch.MATCH
        } | {
            ("relation", item.relation.relation_id)
            for item in context.network_context.relevant_relations
            if item.epoch_match is EpochMatch.MATCH
            and item.applicability is RelationApplicability.CURRENT
        }

    known_context = trusted_context(pack())
    cited_findings: set[str] = set()

    def record_progress(
        *,
        scope_changed: bool = False,
        new_material: bool = False,
        capability_gaps: tuple[str, ...] = (),
        resolved_goal: tuple[object, ...] | None = None,
        outcome: str = "SCOPE_REVIEW",
        turn: DiagnosisTurn | None = None,
    ) -> None:
        nonlocal no_progress
        context = pack()
        turn = turn or approved_turn
        results = {
            (
                stable_claim_id(
                    case.case_id,
                    item.claim.model_copy(update={"polarity": AssertionPolarity.POSITIVE}),
                ),
                item.finding.predicate_truth,
            )
            for item in context.finding_summary
            if item.finding.predicate_truth is not TruthValue.UNKNOWN
        }
        trusted = trusted_context(context)
        gaps = {(scope.revision, gap) for gap in capability_gaps}
        visible = {item.finding.finding_id for item in context.finding_summary}
        cited = {ref for h in turn.hypotheses for ref in h.finding_refs} if turn else set()
        changes: list[JsonValue] = [
            code
            for code, changed in (
                ("SCOPE_CHANGED", scope_changed),
                ("NEW_EVIDENCE_ACCESS", new_material),
                ("NEW_FINDING_RESULT", bool(results - known_results)),
                ("NEW_TRUSTED_CONTEXT", bool(trusted - known_context)),
                ("SUPPORT_UNAVAILABLE", bool(cited - visible - cited_findings)),
                (
                    "CRITICAL_UNKNOWN_RESOLVED",
                    resolved_goal is not None and resolved_goal not in known_resolved,
                ),
                ("NEW_CAPABILITY_GAP", bool(gaps - known_gaps)),
            )
            if changed
        ]
        if outcome != "INVALID_REFERENCE":
            no_progress = 0 if changes else no_progress + 1
        known_results.update(results)
        known_context.update(trusted)
        cited_findings.update(cited - visible)
        if resolved_goal is not None:
            known_resolved.add(resolved_goal)
        known_gaps.update(gaps)
        trace.append(
            "diagnosis_progress",
            {"outcome": outcome, "changes": changes, "consecutive_no_progress": no_progress},
        )

    async def execute_read(proposal: DiagnosisReadProposal) -> None:
        nonlocal pending_read, consecutive_stalls
        pending, pending_read = pending_read, None
        if pending is None or pending[0] != proposal:
            raise ContractViolation("DIAGNOSIS_READ_TURN_NOT_COMMITTED")
        fresh_raw = await commit_read(pending[1], "diagnosis.general", read_seconds())
        assert read_feedback is not None
        if read_feedback.status is ObservationStatus.PERMISSION_DENIED:
            note_stall(read_identity(proposal), "PERMISSION_DENIED")
        else:
            consecutive_stalls = 0
        record_progress(
            outcome=f"DIAGNOSIS_READ_{read_feedback.evidence_status.value}", new_material=fresh_raw,
        )

    async def execute_cli_read(proposal: CliReadProposal) -> None:
        nonlocal pending_cli_read, consecutive_stalls
        pending, pending_cli_read = pending_cli_read, None
        if pending is None or pending[0] != proposal:
            raise ContractViolation("DIAGNOSIS_READ_TURN_NOT_COMMITTED")
        fresh_raw = await commit_read(pending[1], "diagnosis.general", read_seconds())
        assert read_feedback is not None
        if read_feedback.status is ObservationStatus.PERMISSION_DENIED:
            note_stall(read_identity(proposal), "PERMISSION_DENIED")
        else:
            consecutive_stalls = 0
        record_progress(
            outcome=f"DIAGNOSIS_CLI_{read_feedback.status.value}", new_material=fresh_raw,
        )

    async def commit_read(
        admitted: AdmittedDiagnosisRead, role: str, seconds: float, *,
        assignment: VerificationAssignment | None = None,
        host: VerificationHost | None = None,
    ) -> bool:
        nonlocal case, network_context, read_feedback, uncommitted_read, archive_failed
        nonlocal budget_revision
        reused = admitted.reused_from
        if reused is not None:
            observation = next(
                (
                    row for row in reversed(committed_observations)
                    if row.observation_id == reused.observation_id
                ),
                None,
            )
            if observation is None:
                raise ContractViolation("REUSED_OBSERVATION_MISSING")
            feedback = reused.model_copy(update={
                "request": admitted.request,
                "adapter_calls": 0,
                "physical_reads": 0,
                "reused": True,
            })
            uncommitted_read = None
            event = (
                "verification_observation_reused" if assignment is not None else
                "scoping_read_reused" if role == SCOPING_ROLE else "diagnosis_read_reused"
            )
            trace.append(event, {
                **feedback.model_dump(mode="json"),
                "role": role,
                "delegation_id": admitted.request.task_ref,
                "source_observation_id": observation.observation_id,
                "case_revision": case.revision,
                "scope_revision": scope.revision,
                "task_revision": case.task.revision,
                "epochs": epochs.model_dump(mode="json"),
                "remaining_network_reads": (
                    host.remaining_budget(assignment).get(BudgetResource.NETWORK_READ.value, 0)
                    if host is not None and assignment is not None
                    else budget.available(BudgetResource.NETWORK_READ)
                ),
            })
            read_feedback = feedback
            return False

        feedback, result = await admitted.execute(interpreter, remaining_seconds=seconds)
        uncommitted_read = feedback
        (observation,) = admitted.observations.all_for_case(case.case_id)

        staged = ledger.fork()
        for record in result.records:
            staged.append_once(record)
        invalidations = supersede_stale_evidence(
            staged, case_id=case.case_id, new_records=result.records,
            source=f"observation:{observation.observation_id}",
            recorded_at=observation.collected_at,
            observation=observation,
        ) if result.coverage is not None else ()
        relations = relations_from_observation_evidence(observation, result.records).relations
        registered = register_relations(network_context, relations)
        successor = case.advance(CaseStatus.RUNNING)
        physical_reads = (
            feedback.adapter_calls if feedback.physical_reads is None else feedback.physical_reads
        )
        if assignment is not None and host is not None:
            if physical_reads == 0:
                host.refund_read(assignment)
        else:
            budget.commit(admitted.lease, {BudgetResource.NETWORK_READ: physical_reads})

        def persist_read(tx: DomainTransaction) -> None:
            if assignment is not None:
                require_current_read_context(tx, ())
            tx.replace(successor, case.revision)
            persist_material(tx, case.case_id, admitted.observations, staged)
            tx.register_relations(
                case.case_id, relations, expected_revision=network_context.revision,
            )
            persist_budget(tx)

        event = ("verification_read" if assignment is not None else
                 "scoping_read" if role == SCOPING_ROLE else "diagnosis_read")
        trace.append(event, {
            **feedback.model_dump(mode="json"),
            "role": role,
            "delegation_id": admitted.request.task_ref,
            "new_relation_refs": list(registered.added),
            "network_revision": registered.view.revision,
            "initiator": observation.initiator,
            "executor": observation.executor,
            "raw_archive_status": observation.raw_archive_status,
            "raw_archive_error": observation.raw_archive_error,
            "normalization_status": observation.normalization_status,
            "normalization_error": observation.normalization_error,
            "case_revision": successor.revision,
            "scope_revision": scope.revision,
            "task_revision": case.task.revision,
            "epochs": epochs.model_dump(mode="json"),
            "remaining_network_reads": (
                host.remaining_budget(assignment).get(BudgetResource.NETWORK_READ.value, 0)
                if host is not None and assignment is not None
                else budget.available(BudgetResource.NETWORK_READ)
            ),
        }, commit=persist_read)
        uncommitted_read = None
        committed_observations.append(observation)
        archive_failed |= observation.raw_archive_status == "FAILED"
        for record in result.records:
            ledger.append_once(record)
        for invalidation in invalidations:
            ledger.record_invalidation(invalidation)
        case, network_context, read_feedback = successor, registered.view, feedback
        raw_key = diagnosis_read_key(admitted.request, epochs)
        if result.status is EvidenceReadStatus.ACQUIRED and not observation.truncated:
            semantic_refs = tuple(
                row.evidence_id for row in result.records if row.fact.get("kind") != "raw_cli"
            )
            if semantic_refs:
                read_evidence[raw_key] = semantic_refs
        read_results[raw_key] = feedback
        stdout = next((ref for ref in observation.raw_output_refs if ref.stream == "stdout"), None)
        digest = _complete_stdout_digest(observation)
        fresh_raw = digest is not None and digest != raw_reads.get(raw_key)
        if digest is not None:
            raw_reads[raw_key] = digest
        else:
            raw_reads.pop(raw_key, None)

        return fresh_raw and allow_model_raw_output and bool(stdout and stdout.captured_bytes)

    async def delegate_scoping(proposal: ScopingProposal) -> None:
        nonlocal pending_scoping
        pending, pending_scoping = pending_scoping, None
        if pending is None or pending[1] != case.revision or any(
            getattr(pending[0], field) != getattr(proposal, field)
            for field in ("objective", "known_objects", "structural_unknowns", "boundary_devices")
        ):
            raise ContractViolation("SCOPING_TURN_NOT_COMMITTED")
        goal = pending[0]
        link = question_action
        await run_scoping_pass(goal, parent_action_id=pending[2])
        if link is not None and link.action == "DELEGATE_SCOPING" and scoping_result is not None:
            related = QuestionInvestigationResult(
                link=link, outcome="EXECUTED", status=scoping_result.outcome,
                error_code=scoping_result.stop_reason,
                observation_refs=scoping_result.observation_refs,
                evidence_refs=scoping_result.evidence_refs, span_refs=scoping_result.span_refs,
                requires_disposition=True,
            )
            trace.append("diagnosis_scoping_feedback", {
                "delegation_id": scoping_result.delegation_id,
                "question_result": related.model_dump(mode="json"),
            })
            record_question_result(related)

    async def run_scoping_pass(
        goal: ScopingGoal, *, parent_action_id: str | None = None,
        limits: InitialScopingLimits | None = None,
    ) -> None:
        nonlocal scoping_result, case
        delegation_id = f"scoping:{case.case_id}:{case.revision}"
        deadline = monotonic() + (limits.seconds if limits else delegated_scoping_seconds)

        def seconds() -> float:
            return min(deadline - monotonic(), read_seconds())

        initial_budget = dict(budget.used)

        def scoping_availability(resource: BudgetResource) -> int:
            assert limits is not None
            available = budget.available(resource)
            reserve = min(ACCESS_LIMITS.get(resource, 0) // 4, available)
            used = budget.used.get(resource, 0) - initial_budget.get(resource, 0)
            local = {
                BudgetResource.EVIDENCE_ACCESS: limits.max_accesses,
                BudgetResource.MODEL_RAW_BYTES: limits.max_raw_bytes,
            }.get(resource, available)
            return max(0, min(available - reserve, local - used))

        child_access = local_access(
            f"{SCOPING_ROLE}:{delegation_id}", seconds, goal.path_goal,
            availability=scoping_availability if limits else None,
        )
        initial_relations = {row.relation_id for row in network_context.relations}
        initial_spans = {row.span_id for row in child_access.spans()} if child_access else set()
        first_observation = len(committed_observations)
        child_hypotheses = set(goal.hypothesis_refs)
        child_skills = SkillSessionState(
            registry=skill_state.registry,
            platforms=frozenset(
                platform for name, platform in getattr(probe_gw, "_device_platforms", {}).items()
                if name in goal.boundary_devices
            ),
            protocol_domains=frozenset(scope.protocol_domains),
            capabilities=capabilities,
            allowed_operations=case.task.allowed_operations - case.task.denied_operations,
        )
        read_limitations: list[str] = []

        def audit(kind: str, details: dict[str, JsonValue]) -> None:
            trace.append(kind, {
                **details, "case_id": case.case_id, "case_revision": case.revision,
                "role": SCOPING_ROLE, "delegation_id": delegation_id,
                "parent_action_id": parent_action_id,
                "task_revision": case.task.revision, "scope_revision": scope.revision,
            })

        def child_pack(*, take_skill_feedback: bool = False) -> ContextPack:
            observed = {row.observation_id for row in committed_observations[first_observation:]}
            context = pack(
                goal, relation_refs=tuple(
                    row.relation_id for row in network_context.relations
                    if row.relation_id not in initial_relations
                ),
                evidence_refs=tuple(
                    row.evidence_id for row in ledger.active_for_case(case.case_id)
                    if row.observation_id in observed
                ),
                skills=child_skills, role_access=child_access,
                take_skill_feedback=take_skill_feedback,
            )
            state = context.epistemic_state
            return context.model_copy(update={
                "epistemic_state": state.model_copy(update={
                    "hypotheses": tuple(row for row in state.hypotheses
                                        if row.ref in child_hypotheses),
                    "critical_unknowns": tuple(
                        row for row in state.critical_unknowns
                        if child_hypotheses.intersection(row.hypothesis_refs)
                    ),
                }),
                "retained_spans": child_access.spans() if child_access else (),
            })

        async def child_read(
            read: DiagnosisReadProposal | CliReadProposal,
        ) -> tuple[bool, JsonValue | None]:
            nonlocal case
            context = child_pack()
            evidence_refs = read.evidence_refs if isinstance(read, DiagnosisReadProposal) else ()
            try:
                if isinstance(read, DiagnosisReadProposal):
                    if read.operation == READ_CLI:
                        raise ContractViolation("USE_READ_CLI_FOR_COMMAND")
                    admitted = prepare_read(
                        read, context, child_hypotheses, seconds(), role=SCOPING_ROLE,
                        task_ref=delegation_id,
                    )
                else:
                    admitted = prepare_cli_read(
                        read, context, child_hypotheses, seconds(), role=SCOPING_ROLE,
                        task_ref=delegation_id,
                    )
            except (
                BudgetExceeded, ContractViolation, PermissionDenied, UnsupportedCapability,
            ) as exc:
                issue = _cli_admission_issue(exc)
                if issue is None:
                    text = str(exc)
                    issue = {
                        "stage": "HOST_ADMISSION",
                        "code": text.partition(":")[0],
                        "reason": text,
                    }
                return False, issue
            successor = case.advance(CaseStatus.RUNNING)

            def reserve(tx: DomainTransaction) -> None:
                tx.replace(successor, case.revision)
                require_current_read_context(tx, evidence_refs)
                if admitted.reused_from is None:
                    budget.reserve(admitted.lease, {BudgetResource.NETWORK_READ: 1})
                persist_budget(tx)

            if store is None and admitted.reused_from is None:
                budget.reserve(admitted.lease, {BudgetResource.NETWORK_READ: 1})
            trace.append("scoping_read_admitted", {
                "request": admitted.request.model_dump(mode="json"),
                "purpose": read.purpose, "evidence_refs": list(evidence_refs),
                "hypothesis_refs": list(read.hypothesis_refs), "case_revision": successor.revision,
                "delegation_id": delegation_id, "parent_action_id": parent_action_id,
                "role": SCOPING_ROLE,
            }, commit=reserve)
            case = successor
            previously_known = trusted_context(context)
            fresh_raw = await commit_read(admitted, SCOPING_ROLE, seconds())
            if archive_failed:
                return False, {
                    "stage": "HOST_ADMISSION",
                    "code": "RAW_OUTPUT_ARCHIVE_FAILED",
                    "reason": "RAW_OUTPUT_ARCHIVE_FAILED",
                }
            assert read_feedback is not None
            observation = next(
                (
                    row for row in reversed(committed_observations)
                    if row.observation_id == read_feedback.observation_id
                ),
                None,
            )
            if observation is None:
                return False, {
                    "stage": "HOST_ADMISSION",
                    "code": "REUSED_OBSERVATION_MISSING",
                    "reason": "REUSED_OBSERVATION_MISSING",
                }
            if observation.status is not ObservationStatus.SUCCEEDED:
                reason = observation.error_code or observation.status.value
                read_limitations.append(reason)
                return False, {
                    "stage": "HOST_ADMISSION",
                    "code": reason.partition(":")[0],
                    "reason": reason,
                }
            if observation.operation == READ_CLI and not any(
                ref.stream == "stdout" and ref.captured_bytes for ref in observation.raw_output_refs
            ):
                read_limitations.append("RAW_CLI_EMPTY_STDOUT")
            return fresh_raw or bool(trusted_context(child_pack()) - previously_known), None

        searched_skills: set[str] = set()

        def child_load(proposal: SkillLoadProposal) -> tuple[bool, str | None]:
            before = {child_skills.canonical_ref(item) for item in child_skills.slices()[0]}
            status = load_skill(proposal, child_skills, child_hypotheses, child_access.actor
                                if child_access else f"{SCOPING_ROLE}:{delegation_id}")
            if status in {"LOADED", "REUSED"}:
                after = {child_skills.canonical_ref(item) for item in child_skills.slices()[0]}
                return bool(after - before), None
            if status == "CATALOG_SEARCHED" and proposal.query is not None:
                query = proposal.query.casefold().strip()
                fresh = query not in searched_skills
                searched_skills.add(query)
                return fresh, None
            return False, status

        audit("scoping_started", {"network_revision": network_context.revision})
        findings, stop_reason, calls = await investigate_structure(
            agent=ModelScopingAgent(model), delegation_id=delegation_id, goal=goal,
            pack=lambda: child_pack(take_skill_feedback=True), read=child_read,
            load_skill=child_load, access=child_access, budget=budget, limits=limits,
            active_evidence_ids=active_evidence_ids, remaining_calls=model_calls_remaining,
            seconds=seconds, audit=audit,
        )
        rows = committed_observations[first_observation:]
        observation_ids = {row.observation_id for row in rows}
        new_evidence = tuple(
            row.evidence_id for row in ledger.active_for_case(case.case_id)
            if row.observation_id in observation_ids
        )
        new_spans = tuple(
            row.span_id for row in child_access.spans() if row.span_id not in initial_spans
        ) if child_access else ()
        selected = set(findings.relation_refs if findings else ())
        new_relations = tuple(
            row for row in network_context.relations if row.relation_id not in initial_relations
        )
        used = {
            resource.value: count - initial_budget.get(resource, 0)
            for resource, count in budget.used.items() if count > initial_budget.get(resource, 0)
        }
        remaining = model_calls_remaining()
        successor = case.advance(CaseStatus.RUNNING)
        result = build_scoping_result(
            delegation_id=delegation_id, goal=goal, findings=findings, stop_reason=stop_reason,
            model_calls=calls, case_revision=successor.revision, scope_revision=scope.revision,
            network_revision=network_context.revision, new_relations=new_relations,
            selected_relations=tuple(
                row for row in network_context.relations if row.relation_id in selected
            ),
            observation_operations={row.observation_id: row.operation for row in rows},
            active_evidence_ids=active_evidence_ids(), new_evidence=new_evidence,
            new_spans=new_spans, budget_used=used, allow_raw=allow_model_raw_output,
            local_access_available=child_access is not None,
            successful_observation=limits is not None and any(
                row.status is ObservationStatus.SUCCEEDED and (
                    row.operation != READ_CLI or any(
                        ref.stream == "stdout" and ref.captured_bytes
                        for ref in row.raw_output_refs
                    )
                ) for row in rows
            ),
            read_limitations=tuple(read_limitations),
        )

        path_result = None
        if goal.path_goal is not None:
            refresh_projection_evidence()
            deadline_at = monotonic() + max(0, seconds())
            path_result = reconstruct_path(
                goal.path_goal, structural_projection(current_pairs(), staged=result),
                current_path_evidence, deadline=deadline_at,
            ).model_copy(update={
                "case_revision": successor.revision, "delegation_id": delegation_id,
            })
            outcome = (
                "ANSWERED" if path_result.completeness == "COMPLETE"
                else "PARTIAL" if path_result.paths or result.outcome == "ANSWERED"
                else result.outcome
            )
            result = result.model_copy(update={
                "path_result": path_result, "outcome": outcome,
                "unresolved": (
                    findings.unresolved if findings and findings.unresolved
                    else () if outcome == "ANSWERED"
                    else result.unresolved or goal.structural_unknowns
                ),
            })

        cited_evidence = tuple(dict.fromkeys((
            *(findings.evidence_refs if findings else ()),
            *(ref for _, candidate in result_candidates(result) for ref in candidate.evidence_refs),
        )))
        cited_spans = {
            *(findings.span_refs if findings else ()),
            *(ref for _, candidate in result_candidates(result) for ref in candidate.span_refs),
        }

        path_evidence = tuple(dict.fromkeys(
            ref for chain in path_result.paths for hop in chain.hops for ref in hop.evidence_refs
        )) if path_result is not None else ()
        if path_result is not None:
            cited_spans.update(
                ref for chain in path_result.paths for hop in chain.hops for ref in hop.span_refs
            )

        def persist_result(tx: DomainTransaction) -> None:
            tx.replace(successor, case.revision)
            require_current_read_context(tx, (*cited_evidence, *path_evidence))
            if any(tx.span(case.case_id, ref) is None for ref in cited_spans):
                raise ContractViolation("SCOPING_SPAN_CONTEXT_CHANGED")
            persist_budget(tx)
            if tx.network_view(case.case_id).revision != network_context.revision:
                raise ContractViolation("SCOPING_NETWORK_CONTEXT_CHANGED")

        trace.append("scoping_result", {
            **result.model_dump(mode="json"),
            "parent_action_id": parent_action_id, "role": SCOPING_ROLE,
            "remaining_llm_calls": remaining, "task_revision": case.task.revision,
            "epochs": epochs.model_dump(mode="json"),
        }, commit=persist_result)
        case, scoping_result = successor, result
        scoping_history.append(result)
        previous_delegations[scoping_goal_key(goal)] = scoping_snapshot(goal.path_goal, path_result)
        if limits is not None:
            return
        record_progress(
            outcome=f"SCOPING_{result.outcome}",
            new_material=bool(new_spans or new_evidence or new_relations or any(
                candidate.revises for _, candidate in result_candidates(result)
            )),
        )

    def inspect_evidence(action: EvidenceAction) -> None:
        nonlocal pending_access, consecutive_stalls
        approved, pending_access = pending_access, None
        if access is None or approved != action:
            raise ContractViolation("EVIDENCE_ACCESS_TURN_NOT_COMMITTED")
        new_material = access.execute(action)
        if isinstance(action.root, SearchEvidenceAction) and access.exhausted_empty_search:
            note_stall(action.root.model_dump(mode="json", exclude_none=True), "EMPTY_ARCHIVE_SEARCH")
            new_material = False
        elif new_material:
            consecutive_stalls = 0
        record_progress(outcome="EVIDENCE_ACCESS", new_material=new_material)

    def execute_load_skill(proposal: SkillLoadProposal) -> None:
        nonlocal pending_skill_load
        approved, pending_skill_load = pending_skill_load, None
        if approved != proposal:
            raise ContractViolation("SKILL_LOAD_TURN_NOT_COMMITTED")
        before = {skill_state.canonical_ref(item) for item in skill_state.slices()[0]}
        status = load_skill(proposal, skill_state, known_hypotheses, "diagnosis.general")
        after = {skill_state.canonical_ref(item) for item in skill_state.slices()[0]}
        record_progress(outcome=f"SKILL_{status}", new_material=bool(after - before))

    def load_skill(
        proposal: SkillLoadProposal, state: SkillSessionState, hypotheses: Collection[str],
        actor: str,
    ) -> str:
        nonlocal case_skill_loads
        if proposal.skill_id is not None:
            fb = state.load(
                proposal.skill_id,
                proposal.section,
                active_hypothesis_refs=sorted(hypotheses),
                remaining_case_loads=skill_state.max_load_calls - case_skill_loads,
            )
            if fb.status == "LOADED":
                case_skill_loads += 1
            trace.append("skill_loaded", {
                "actor": actor,
                "skill_id": fb.skill_id,
                "section_id": fb.section_id,
                "status": fb.status,
                "applicability_status": fb.applicability_status,
                "knowledge_projection": (
                    KnowledgeProjection.capture(item).model_dump(mode="json")
                    if fb.status == "LOADED" and (item := next(
                        (item for item in reversed(state.historical_slices())
                         if (item.skill_id, item.section_id) == (fb.skill_id, fb.section_id)),
                        None,
                    )) else None
                ),
                **state.metrics,
            })
        else:
            assert proposal.query is not None
            fb = state.search(proposal.query)
            trace.append("skill_discovered", {
                "actor": actor,
                "query": proposal.query,
                "matches": len(fb.matching_skills),
                **state.metrics,
            })
        return fb.status

    async def review_scope(proposal: ReviseScopeAction | ScopeExpansionRequest) -> str:
        nonlocal scope
        request = (
            proposal.to_scope_expansion_request(
                request_id=f"scope-req:{case.case_id}:{case.revision}",
                goal_id=f"diagnosis:{case.case_id}",
                case_id=case.case_id,
                current_scope_ref=scope.scope_id,
            )
            if isinstance(proposal, ReviseScopeAction)
            else proposal
        )
        lease = f"scope:{request.request_id}"
        quota = {BudgetResource.SCOPE_PIVOT: 1}
        try:
            if set(request.supporting_evidence_refs) - active_evidence_ids():
                raise ContractViolation("INVALID_SCOPE_EVIDENCE_REFS")
            candidate = revise_scope(scope, request, task=case.task)
            if candidate == scope:
                record_progress()
                return "SCOPE_UNCHANGED"
            budget.reserve(lease, quota)
            budget.commit(lease, quota)
        except (BudgetExceeded, ContractViolation, PermissionDenied) as exc:
            trace.append("scope_review", {"request_id": request.request_id, "reason": str(exc)})
            record_progress()
            return str(exc)

        def persist_scope(tx: DomainTransaction) -> None:
            tx.replace_scope(candidate, expected_revision=scope.revision)
            persist_budget(tx)

        trace.append("scope_revised", candidate.model_dump(mode="json"), commit=persist_scope)
        scope = candidate
        for host in assignment_hosts:
            revised = host.revise_scope(scope)
            if revised:
                trace.append("verification_obligations_revised", {
                    "scope_ref": scope.scope_id, "scope_revision": scope.revision,
                    "obligations": [item.model_dump(mode="json") for item in revised],
                })
        assignment_hosts.clear()
        current.clear()
        record_progress(scope_changed=True)
        return f"SCOPE_REVISED: {scope.scope_id} revision {scope.revision}"

    def authorize(call: VerificationCall) -> VerificationWork | VerificationReport:
        nonlocal pending_verification
        committed = pending_verification
        pending_verification = None
        if committed is None or committed[0].verify_call != call:
            raise ContractViolation("VERIFICATION_TURN_NOT_COMMITTED")
        turn, turn_revision = committed
        context = pack()
        goal = _bind_verification_goal(
            call.goal,
            case_id=case.case_id,
            diagnosis_revision=turn_revision,
            scope_id=scope.scope_id,
            goal_ids=goal_ids,
        )

        def blocked(
            stop: str,
            reason: str,
            issue: VerificationReferenceIssue | None = None,
        ) -> VerificationReport:
            report = VerificationReport(
                case_id=case.case_id,
                goal_id=goal.goal_id,
                assignment_ref=f"unissued:{goal.goal_id}",
                status=GoalResolutionStatus.BLOCKED,
                answer=stop,
                goal_question=goal.question,
                stop_reason=stop,
                rounds=0,
                decision_impact=goal.expected_decision_impact,
                reason_codes=(stop,),
                unresolved_conditions=(reason,),
                unresolved_unknown_refs=goal.critical_unknown_refs,
                reference_issues=(issue,) if issue else (),
            )
            trace.record("verification_report", report)
            record_progress(
                capability_gaps=(
                    (call.requested_operation,)
                    if stop == "UNSUPPORTED" and call.requested_operation is not None
                    else ()
                ),
                outcome=stop,
                turn=turn,
            )
            return report

        issue = _goal_reference_issue(goal, turn, context, goal_ids)
        if issue is not None:
            return blocked("INVALID_REFERENCE", f"Invalid reference in {issue.field}", issue)
        addressed = tuple(
            item for item in context.epistemic_state.critical_unknowns
            if item.ref in goal.critical_unknown_refs
        )
        if goal.goal_id in goal_ids:
            return blocked(
                "INVALID_REFERENCE",
                "Goal ID already issued",
                VerificationReferenceIssue(
                    field="goal.goal_id",
                    code="DUPLICATE_GOAL_ID",
                    invalid_refs=(goal.goal_id,),
                    reference_source="provide a new goal ID for the current Case",
                ),
            )
        try:
            if goal.route_input_finding_ref is not None:
                finding_ref = goal.route_input_finding_ref
                row = next((item for item in context.finding_summary
                            if item.finding.finding_id == finding_ref), None)
                if (
                    row is None or finding_ref not in delivered_question_basis
                    or finding_ref not in decisive_finding_ids(context.finding_summary)
                    or row.claim.subject.object_type is not ObjectType.BGP_ROUTE
                    or row.claim.predicate is not PredicateName.EXISTS
                    or row.finding.predicate_truth is not TruthValue.TRUE
                ):
                    return blocked("INVALID_REFERENCE", "Use a current delivered route existence Finding.",
                        VerificationReferenceIssue(
                            field="goal.route_input_finding_ref",
                            code="ROUTE_INPUT_FINDING_INAPPLICABLE", invalid_refs=(finding_ref,),
                            reference_source="current delivered TRUE BGP_ROUTE EXISTS Finding",
                        ),
                    )
                sources = [
                    ref for ref in dict.fromkeys(row.finding.positive_evidence_refs)
                    if (goal.route_input_evidence_ref is None or ref == goal.route_input_evidence_ref)
                    and _route_input_issue(call.model_copy(update={
                        "goal": goal.model_copy(update={"route_input_evidence_ref": ref}),
                    }), case, scope, ledger, epochs) is None
                ]
                if len(sources) != 1:
                    return blocked("INVALID_REFERENCE",
                        "The Finding must supply one applicable actual NLRI for the policy target.",
                        VerificationReferenceIssue(
                            field="goal.route_input_finding_ref",
                            code="ROUTE_INPUT_FINDING_SOURCE_MISMATCH", invalid_refs=(finding_ref,),
                            reference_source="unique actual route evidence matching device, peer, "
                                             "direction, VRF, address family and target NLRI",
                        ),
                    )
                goal = goal.model_copy(update={"route_input_evidence_ref": sources[0]})
                call = call.model_copy(update={"goal": goal})
            elif (
                goal.route_input_evidence_ref is not None
                and goal.route_input_evidence_ref not in delivered_question_basis
            ):
                return blocked("INVALID_REFERENCE", "Use an actually delivered route input.",
                    VerificationReferenceIssue(
                        field="goal.route_input_evidence_ref",
                        code="ROUTE_INPUT_EVIDENCE_NOT_DELIVERED",
                        invalid_refs=(goal.route_input_evidence_ref,),
                        reference_source="delivered route evidence or a current route Finding",
                    ),
                )
            route_issue = _route_input_issue(call, case, scope, ledger, epochs)
            if route_issue is not None:
                return blocked("INVALID_REFERENCE", route_issue.reference_source, route_issue)
            if call.requested_operation is not None:
                if call.requested_operation not in installed_verification_operations:
                    raise UnsupportedCapability(
                        f"No end-to-end checker and read path for {call.requested_operation}"
                    )
                if call.requested_operation not in verification_operations:
                    raise PermissionDenied(f"READ_NOT_AUTHORIZED: {call.requested_operation}")
            for target in call.targets:
                if not case.task.can_read(target.device):
                    raise PermissionDenied(f"READ_NOT_AUTHORIZED: {target.device}")
                if scope.ready and not scope.admits(target):
                    raise ContractViolation(
                        f"OUTSIDE_INVESTIGATION_SCOPE: {target.device}; use revise_scope "
                        "with a task-related rationale and the current scope revision"
                    )
                if call.requested_operation is not None:
                    required = _BGP_VERIFICATION_SELECTORS.get(call.requested_operation, ())
                    if missing := [field for field in required if not getattr(target, field)]:
                        raise ContractViolation(
                            f"INCOMPLETE_VERIFICATION_TARGET: {target.device} needs "
                            f"{', '.join(missing)} for {call.requested_operation}"
                        )
                    if call.requested_operation in (READ_BGP_ROUTE, READ_IP_ROUTE):
                        try:
                            _ROUTE_PREFIX.validate_python(target.prefix)
                        except ValidationError as exc:
                            raise ContractViolation(
                                f"INVALID_VERIFICATION_TARGET: {target.device} prefix "
                                f"{target.prefix!r} must be a CIDR with zero host bits. "
                                "For a destination address use /32 (IPv4) or /128 (IPv6); "
                                "for an exact route use the canonical network prefix."
                            ) from exc
                if target.peer is not None:
                    try:
                        ip_address(target.peer)
                    except ValueError as exc:
                        raise ContractViolation(
                            "UNKNOWN_PEER_IP: use a concrete peer IP from approved context"
                        ) from exc
            key = _goal_key(call, context)
            if (
                call.requested_operation is None
                and (previous_open := completed_open_goals.get(key)) is not None
            ):
                previous_report, evidence_ids, observation_ids, resource_remaining = previous_open
                prior_host, prior_assignment = completed_assessments[previous_report.goal_id]
                bound = dict(hypothesis_bindings[prior_assignment.assignment_ref])
                current_bindings = {
                    row.ref: row.last_revision for row in context.epistemic_state.hypotheses
                    if row.ref in goal.hypothesis_refs
                }
                if (
                    bound == current_bindings
                    and evidence_ids == active_evidence_ids()
                    and observation_ids == tuple(
                        row.observation_id for row in committed_observations
                    )
                    and all(budget.available(resource) <= amount
                            for resource, amount in resource_remaining.items())
                    and prior_host.assessment_projection(prior_assignment) == previous_report.agent_assessment
                ):
                    # Return feedback at its admitted identity. No new goal or
                    # assignment is registered and nothing is promoted to an answer.
                    trace.append("verification_assessment_feedback_reused", {
                        "requested_goal_id": goal.goal_id,
                        "source_goal_id": previous_report.goal_id,
                        "assignment_ref": previous_report.assignment_ref,
                    })
                    record_progress(outcome="REUSED_ASSESSMENT_FEEDBACK", turn=turn)
                    return previous_report.model_copy(deep=True)
            if previous := answered_goals.get(key):
                report, evidence_ids = previous
                visible = {item.finding.finding_id for item in context.finding_summary}
                if evidence_ids == active_evidence_ids() and visible.issuperset(
                    report.finding_refs
                ):
                    reused = report.model_copy(
                        update={
                            "goal_id": goal.goal_id,
                            "obligations": (),
                            "reused_goal_ref": report.goal_id,
                            "stop_reason": "REUSED_RESULT",
                            "reason_codes": ("REUSED_RESULT",),
                            "rounds": 0,
                            "observation_refs": (),
                            "span_refs": (),
                            "accepted_assessments": (),
                            "current_assessment_refs": (),
                            "rejected_assessments": (),
                            "open_assessment_status": "NONE",
                            "agent_assessment": None,
                            "goal_analysis": None,
                            "goal_analysis_history": (),
                            "investigation": None,
                            "read_statuses": (),
                            "read_coverages": (),
                            "reference_issues": (),
                            "decision_impact": goal.expected_decision_impact,
                        }
                    )
                    goal_ids.add(goal.goal_id)
                    trace.record("verification_report", reused)
                    record_progress(outcome="REUSED_RESULT", turn=turn)
                    return reused
            if (
                call.requested_operation is not None
                and budget.available(BudgetResource.VERIFY_STEP) == 0
            ):
                return blocked("VERIFICATION_BUDGET_EXHAUSTED", "No verification steps remain")
            assembly = assemble(scope, goal, call.targets, budget, call.requested_operation)
        except UnsupportedCapability as exc:
            return blocked("UNSUPPORTED", str(exc))
        except BudgetExceeded as exc:
            return blocked("BUDGET_EXCEEDED", str(exc))
        except (ContractViolation, PermissionDenied) as exc:
            return blocked("ASSIGNMENT_REJECTED", str(exc))
        trace.append(
            "verification_assignment",
            assembly.assignment.model_dump(mode="json"),
            commit=persist_budget,
        )
        goal_ids.add(goal.goal_id)
        assignment_hosts.append(assembly.host)
        host, assignment = assembly.host, assembly.assignment
        hypothesis_bindings[assignment.assignment_ref] = tuple(
            (row.ref, row.last_revision) for row in context.epistemic_state.hypotheses
            if row.ref in goal.hypothesis_refs
        )
        verifier_role = "diagnosis.verifier"
        verifier_actor = assignment.assignment_ref
        input_ref = goal.route_input_evidence_ref
        bound_input = ledger.get(input_ref) if input_ref else None
        input_source = next((
            row for row in committed_observations
            if bound_input is not None and row.observation_id == bound_input.observation_id
            and row.status is ObservationStatus.SUCCEEDED
        ), None)

        def verifier_seconds() -> float:
            return min(read_seconds(), host.remaining_seconds(assignment))

        def permits_observation(row: ObservationRecord) -> bool:
            return row.request is not None and host.permits_observation(assignment, row.request)

        def permits_raw(row: ObservationRecord) -> bool:
            # Structured adapters may capture a larger raw view before local normalization.
            return assignment.granted_scope.contains_exact_target(
                InvestigationTarget(device=row.device),
            )

        def observation_is_fresh(row: ObservationRecord, now: datetime | None = None) -> bool:
            now = host.now() if now is None else now
            return now - timedelta(seconds=read_wall_time_seconds) <= row.collected_at <= now

        verifier_access = local_access(
            verifier_actor, verifier_seconds,
            carry_delivered_text=True,
            access_budget=host.access_budget(assignment, ACCESS_LIMITS) if store else None,
            permits_observation=permits_observation, permits_raw=permits_raw,
            observation_is_fresh=observation_is_fresh,
        )
        # The registry and immutable documents are shared. Delivery history and active
        # context belong to the current actor.
        platform_by_device = getattr(probe_gw, "_device_platforms", {})
        verifier_skills = SkillSessionState(
            registry=skill_state.registry,
            platforms=frozenset(
                platform_by_device[device] for device in assignment.granted_scope.devices
                if device in platform_by_device
            ),
            protocol_domains=frozenset(scope.protocol_domains),
            capabilities=capabilities,
            allowed_operations=assignment.observation_operations,
        )
        verifier_feedback: ReadFeedback | None = None
        refreshed_queries: set[tuple[str, str | None, str | None]] = set()
        attempted_queries: set[tuple[str, str | None, str | None]] = set()

        def visible_rows() -> tuple[ObservationRecord, ...]:
            return tuple(row for row in committed_observations if permits_observation(row))

        def visible_evidence() -> tuple[EvidenceRecord, ...]:
            refresh_projection_evidence()
            observations = {
                row.observation_id for row in visible_rows()
                if row.status is ObservationStatus.SUCCEEDED and observation_is_fresh(row)
            }
            return tuple(
                row for row in ledger.active_for_case(case.case_id)
                if (
                    row.observation_id in observations
                    or (row.evidence_id == input_ref and input_source is not None
                        and observation_is_fresh(input_source))
                )
                and (row.version.config_epoch is None or epochs.config_epoch is None
                     or row.version.config_epoch == epochs.config_epoch)
                and (row.version.state_epoch is None or epochs.state_epoch is None
                     or row.version.state_epoch == epochs.state_epoch)
            )

        def verifier_findings() -> tuple[tuple[AtomicClaim, VerificationFinding], ...]:
            own = tuple(
                (claim, finding) for finding in assembly.findings.all()
                if (claim := host.claim_for_finding(finding.finding_id)) is not None
            )
            scoped = host.scoped_findings(assignment, current_pairs())
            return (*scoped, *((claim, finding) for claim, finding in own
                               if host.current_findings(assignment, ((claim, finding),))))

        def finding_check(item: AssessmentPremise) -> bool:
            applicable = {
                finding.finding_id for claim, finding in verifier_findings()
                if item.finding_claim is None or claim == item.finding_claim
            }
            return set(item.finding_refs) <= applicable

        def delivered_span(ref: str, *, substantive: bool = False) -> bool:
            return verifier_access is not None and verifier_access.delivered_span(
                ref, substantive=substantive,
            )

        def goal_interpretations() -> dict[str, dict]:
            rows = tuple(
                row for row in epistemic.interpretations()
                if set(row["hypothesis_refs"]).intersection(goal.hypothesis_refs)
                and epistemic.interpretation_is_current(row["ref"], row["revision"])
                and all(
                    verifier_access and verifier_access.has_span(ref) for ref in row["span_refs"]
                )
            )
            allowed: dict[str, dict] = {}
            while True:
                before = len(allowed)
                for row in rows:
                    if all(dep in allowed for dep in row["depends_on_interpretations"]):
                        allowed[row["ref"]] = row
                if len(allowed) == before:
                    return allowed

        def grounded_interpretations() -> dict[str, set[str]]:
            rows = goal_interpretations()
            grounded: dict[str, set[str]] = {}
            while True:
                before = len(grounded)
                for ref, row in rows.items():
                    spans = row["span_refs"]
                    dependencies = row["depends_on_interpretations"]
                    if (
                        ref not in grounded and (spans or dependencies)
                        and not row["unresolved_preconditions"]
                        and all(delivered_span(span, substantive=True) for span in spans)
                        and all(dep in grounded for dep in dependencies)
                    ):
                        grounded[ref] = {*spans, *(span for dep in dependencies
                                                   for span in grounded[dep])}
                if len(grounded) == before:
                    return grounded

        def interpretation_basis_digests() -> dict[str, str]:
            digests: dict[str, str] = {}
            for ref, row in goal_interpretations().items():
                parents = {parent: digests[parent] for parent in row["depends_on_interpretations"]}
                manifest = dumps((row, parents), sort_keys=True, separators=(",", ":"))
                digests[ref] = sha256(manifest.encode()).hexdigest()
            return digests

        def aggregation_context(
            records: tuple[AssessmentRecord, ...], now: datetime,
        ) -> AssessmentContext:
            refresh_projection_evidence()
            applicable = (
                case.case_id == goal.case_id
                and case.task.revision == assignment.granted_scope.task_contract_revision
                and scope.revision == assignment.granted_scope.revision
            )
            if applicable and store is not None:
                with store.transaction(write=False) as tx:
                    applicable = tx.get(case.case_id).task == case.task
            # A changed assignment invalidates the assessment, not necessarily
            # its evidence. Keep material checks independent of applicability.
            if not records:
                return AssessmentContext(scope.revision, applicable)

            # Current assessment uses the Case's configured read horizon, anchored
            # to physical collection. Finishing the subtask does not renew that clock.
            observations = {row.observation_id: row for row in visible_rows()}
            if input_source is not None:
                observations[input_source.observation_id] = input_source
            issues: dict[str, str] = {}
            times: dict[str, datetime] = {}
            versions: dict[str, tuple[str | None, str | None]] = {}

            def usable(ref: str, source: ObservationRecord) -> bool:
                if not observation_is_fresh(source, now):
                    issues[ref] = "OBSERVATION_OUTSIDE_FRESHNESS_WINDOW"
                    return False
                if any(
                    expected is not None and source.payload.get(key) != expected
                    for key, expected in epochs.model_dump().items()
                ):
                    issues[ref] = "OBSERVATION_EPOCH_NOT_CURRENT"
                    return False
                times[source.observation_id] = source.collected_at
                config_epoch = source.payload.get("config_epoch")
                state_epoch = source.payload.get("state_epoch")
                versions[source.observation_id] = (
                    config_epoch if isinstance(config_epoch, str) else None,
                    state_epoch if isinstance(state_epoch, str) else None,
                )
                return True

            spans = {}
            if verifier_access:
                span_refs = {ref for record in records for ref in record.grounding_span_refs}
                for ref in sorted(span_refs):
                    source = verifier_access.assessment_span_source(ref)
                    if source is not None and usable(ref, source):
                        spans[ref] = source.observation_id

            pairs = verifier_findings()
            evidence = {}
            absence_domains = {}
            evidence_refs = {
                *(ref for record in records for ref in record.proposal.evidence_refs),
                *(ref for _, finding in pairs for ref in finding.evidence_refs),
            }
            for row in visible_evidence():
                if row.evidence_id not in evidence_refs:
                    continue
                source = observations[row.observation_id]
                if row.version.observed_at != source.collected_at or any(
                    expected is not None and actual != expected for expected, actual in (
                        (epochs.config_epoch, row.version.config_epoch),
                        (epochs.state_epoch, row.version.state_epoch),
                    )
                ):
                    issues[row.evidence_id] = "EVIDENCE_VERSION_NOT_CURRENT"
                    continue
                if usable(row.evidence_id, source):
                    evidence[row.evidence_id] = source.observation_id
                    if domain := observed_absence_domain(row):
                        absence_domains[row.evidence_id] = domain

            interpretations = grounded_interpretations()
            return AssessmentContext(
                scope_revision=scope.revision,
                assignment_applicable=applicable,
                spans=spans,
                evidence=evidence,
                interpretations={
                    ref: tuple(sorted(closure)) for ref, closure in interpretations.items()
                    if closure <= spans.keys()
                },
                interpretation_basis_digests=interpretation_basis_digests(),
                findings=tuple(
                    (claim, finding) for claim, finding in pairs
                    if set(finding.evidence_refs) <= evidence.keys()
                ),
                absence_domains=absence_domains,
                observation_times=times,
                observation_epochs=versions,
                material_issues=issues,
            )

        delivered_verifier_evidence: set[str] = set()
        delivered_verifier_findings: dict[str, AtomicClaim] = {}
        projected_verifier_evidence: tuple[str, ...] = ()
        projected_verifier_findings: dict[str, AtomicClaim] = {}

        host.set_assessment_context(
            has_span=delivered_span,
            span_basis=lambda ref: delivered_span(ref, substantive=True),
            assessment_window=verifier_access.assessment_window if verifier_access else None,
            delivered_evidence_refs=lambda: delivered_verifier_evidence,
            delivered_finding_claims=lambda: delivered_verifier_findings,
            evidence_refs=lambda: tuple(row.evidence_id for row in visible_evidence()),
            available_finding_ids=lambda: tuple(
                finding.finding_id for _, finding in verifier_findings()
            ),
            finding_check=finding_check,
            available_interpretation_refs=lambda: tuple(goal_interpretations()),
            interpretation_span_refs=grounded_interpretations,
            interpretation_basis_digests=interpretation_basis_digests,
            available_knowledge_refs=verifier_skills.knowledge_refs,
            aggregation_context=aggregation_context,
        )

        projected_knowledge: tuple[str, ...] = ()
        knowledge_deliveries: list[tuple[str, ...]] = []

        def note_verifier_delivery(feedback: object, invocation: str) -> None:
            if verifier_access is not None:
                verifier_access.delivered(feedback, invocation)
            delivered_verifier_evidence.update(projected_verifier_evidence)
            if verifier_access is not None:
                delivered_verifier_evidence.update(
                    ref for ref, observation in projected_verifier_raw.items()
                    if verifier_access.delivered_answer_receipts(observation)
                )
            delivered_verifier_findings.update(projected_verifier_findings)
            if isinstance(feedback, dict) and feedback.get("active") is True:
                normalized = feedback.get("normalized_evidence")
                if isinstance(normalized, dict) and isinstance(ref := normalized.get("evidence_id"), str):
                    delivered_verifier_evidence.add(ref)
            if projected_knowledge and (
                not knowledge_deliveries or knowledge_deliveries[-1] != projected_knowledge
            ):
                knowledge_deliveries.append(projected_knowledge)

        projected_verifier_raw: dict[str, str] = {}

        def verifier_relations(
            pairs: Sequence[tuple[AtomicClaim, VerificationFinding]],
        ) -> RelationProjection:
            return structural_projection(
                pairs,
                permitted=lambda row: permits_observation(row) and observation_is_fresh(row),
                role_access=verifier_access,
            )

        def verifier_pack() -> ContextPack:
            nonlocal projected_knowledge, projected_verifier_evidence, projected_verifier_findings
            nonlocal projected_verifier_raw
            material = InMemoryEvidenceLedger()
            records = visible_evidence()
            for row in records:
                material.append_once(row)
            catalog, omitted_catalog = verifier_skills.catalog()
            slices, omitted_slices = verifier_skills.slices()
            projected_knowledge = tuple(verifier_skills.canonical_ref(item) for item in slices)
            feedback = verifier_feedback
            if feedback is not None and verifier_access is not None:
                feedback = feedback.model_copy(update={
                    "archived_stdout": verifier_access.archived_stdout_hint(feedback.observation_id),
                })
            result = build_context_pack(
                case=case, scope=assignment.granted_scope, context=case_context,
                network_view=network_context, ledger=material, capabilities=capabilities,
                budget=budget, budget_stage="VERIFICATION", epochs=epochs,
                findings=(applicable_pairs := verifier_findings()), observations=visible_rows(),
                relation_projection=verifier_relations(applicable_pairs),
                read_feedback=feedback,
                skill_catalog=catalog, omitted_skills=omitted_catalog,
                knowledge_slices=slices, omitted_knowledge_slices=omitted_slices,
                skill_feedback=verifier_skills.take_feedback(),
                retained_spans=verifier_access.spans(limit=None) if verifier_access else (),
                focus=ContextPackFocus(
                    object_hints=tuple(sorted(assignment.granted_scope.devices)),
                    evidence_max_items=24,
                    evidence_detail_ids=tuple(
                        ref for ref in (*goal.evidence_refs, *(
                            verifier_feedback.evidence_refs if verifier_feedback else ()
                        ), goal.route_input_evidence_ref) if ref and material.get(ref) is not None
                    ),
                ),
            )
            raw_text_devices = sorted({
                target.device for target in assignment.granted_scope.targets
                if target == InvestigationTarget(device=target.device)
            }) if allow_model_raw_output else []
            projected_verifier_raw = {
                row.evidence_id: row.observation_id for row in result.evidence_summary
                if row.active and row.epoch_match is not EpochMatch.MISMATCH and row.fact.get("kind") == "raw_cli"
            }
            projected_verifier_evidence = tuple(
                row.evidence_id for row in result.evidence_summary
                if row.fact.get("kind") != "raw_cli" or (
                    verifier_access and verifier_access.delivered_answer_receipts(row.observation_id)
                )
            )
            projected_verifier_findings = {
                row.finding.finding_id: row.claim for row in result.finding_summary
            }
            delegated = current_epistemic()
            result = result.model_copy(update={"epistemic_state": delegated.model_copy(update={
                "hypotheses": tuple(HypothesisStateSummary(
                    ref=row.ref, mechanism=row.mechanism, assessment=row.assessment,
                    rationale=row.rationale, evidence_assessment=row.evidence_assessment,
                    last_revision=row.last_revision,
                    alternative_to=tuple(ref for ref in row.alternative_to if ref in goal.hypothesis_refs),
                ) for row in delegated.hypotheses if row.ref in goal.hypothesis_refs),
                "critical_unknowns": (),
            })})
            return result.model_copy(update={
                "reasoning_graph": (
                    reasoning_graph(result, assignment=assignment) if completed_assessments else None
                ),
                "evidence_access_options": (
                    {"available": True, "raw_text_authorized": bool(raw_text_devices),
                     "raw_text_devices": raw_text_devices,
                     "normalized_config_devices": sorted(assignment.normalized_config_devices),
                     "delivered_windows": verifier_access.delivered_windows(),
                     "remaining": verifier_access.remaining(),
                     "get_reasoning_graph": True, "get_relation": True,
                     "list_relations": True} if verifier_access else {}
                ),
                "available_capabilities": tuple(
                    item for item in result.available_capabilities
                    if item.operation in assignment.observation_operations
                ),
                "remaining_budget": {
                    BudgetResource(resource): amount
                    for resource, amount in host.remaining_budget(assignment).items()
                },
            })

        def check_verifier_context() -> None:
            if store is not None:
                with store.transaction(write=False) as tx:
                    stored = tx.get(case.case_id)
                    if stored.task != case.task:
                        raise PermissionDenied("STALE_TASK_CONTRACT")
                    if stored.status is not CaseStatus.RUNNING:
                        raise PermissionDenied("CASE_INACTIVE")
                    require_current_read_context(tx, ())

        async def investigate(
            action: ReadNetworkAction | ReadCliAction | LoadSkillAction,
        ) -> ReadFeedback | str:
            nonlocal verifier_feedback
            if verifier_seconds() <= 0:
                raise ContractViolation("VERIFICATION_INVESTIGATION_DEADLINE")
            if isinstance(action, LoadSkillAction):
                return load_skill(
                    action.request, verifier_skills, goal.hypothesis_refs, verifier_actor,
                )
            read = action.request
            op = action.request.operation if isinstance(action, ReadNetworkAction) else READ_CLI
            try:
                if op not in assignment.observation_operations:
                    raise PermissionDenied("OBSERVATION_OPERATION_NOT_AUTHORIZED")
                if isinstance(action, ReadNetworkAction) and op == READ_CLI:
                    raise ContractViolation("USE_READ_CLI_FOR_COMMAND")
                observations = InMemoryObservationStore()
                gateway = read_gateway(case, observations, verifier_role)
                context = verifier_pack()
                seconds = verifier_seconds()
                if isinstance(action, ReadCliAction):
                    admitted = admit_cli_read(
                        case=case, proposal=action.request, context=context,
                        hypothesis_refs=goal.hypothesis_refs, budget=None, gateway=gateway,
                        observations=observations, remaining_seconds=seconds, raw_reads={},
                        task_ref=assignment.assignment_ref,
                    )
                else:
                    admitted = admit_diagnosis_read(
                        case=case, proposal=action.request, context=context,
                        hypothesis_refs=goal.hypothesis_refs, budget=None, gateway=gateway,
                        observations=observations, remaining_seconds=seconds, read_evidence={},
                        active_evidence_ids=active_evidence_ids(),
                        task_ref=assignment.assignment_ref,
                    )
                if not host.permits_observation(assignment, admitted.request):
                    raise PermissionDenied("OBSERVATION_OUTSIDE_ASSIGNMENT")
                key = diagnosis_read_key(admitted.request, epochs)
                if store is not None:
                    with store.transaction(write=False) as tx:
                        require_current_read_context(tx, ())
                cached = read_results.get(key)
                source = next(
                    (row for row in reversed(committed_observations)
                     if cached and row.observation_id == cached.observation_id),
                    None,
                )
                now = host.now()
                fresh = (
                    source is not None and permits_observation(source)
                    and observation_is_fresh(source, now)
                    and all(expected is None or source.payload.get(name) == expected
                            for name, expected in epochs.model_dump().items())
                )
                complete = (
                    cached is not None and source is not None and fresh
                    and cached.status.value == "SUCCEEDED" and not cached.truncated
                    and (
                        allow_model_raw_output and permits_raw(source) and key in raw_reads
                        or cached.evidence_status is EvidenceReadStatus.ACQUIRED
                        and key in read_evidence
                    )
                    and set(cached.evidence_refs) <= active_evidence_ids()
                )
                if complete and cached is not None:
                    if not read.refresh_reason:
                        trace.append("verification_observation_reused", {
                            "assignment_ref": assignment.assignment_ref,
                            "goal_id": goal.goal_id,
                            "observation_id": cached.observation_id,
                            "purpose": read.purpose,
                        })
                        verifier_feedback = cached.model_copy(update={
                            "adapter_calls": 0, "physical_reads": 0, "reused": True,
                        })
                        return verifier_feedback
                    conflict_inquiry = (
                        action.sampling_intent == "CONFLICT"
                        and bool(action.material_gap) and bool(action.expected_outcomes)
                    )
                    if action.sampling_intent not in {"TIME_SERIES", "STATE_CHANGE"} and (
                        not conflict_inquiry
                    ):
                        raise ContractViolation(
                            "REFRESH_REQUIRES_TEMPORAL_PLAN_OR_EXPLICIT_CONFLICT_INQUIRY",
                        )
                    if key in refreshed_queries:
                        raise ContractViolation("INVESTIGATION_REFRESH_ALREADY_ATTEMPTED")
                elif key in attempted_queries and (source is None or fresh):
                    raise ContractViolation("INVESTIGATION_READ_ALREADY_ATTEMPTED")
                host.charge_read(assignment, admitted.request)
                attempted_queries.add(key)
                if complete and read.refresh_reason:
                    refreshed_queries.add(key)
            except (
                BudgetExceeded, ContractViolation, PermissionDenied, UnsupportedCapability,
            ) as exc:
                trace.append("verification_read_rejected", {
                    "assignment_ref": assignment.assignment_ref, "operation": op,
                    "device": read.device, "reason": str(exc),
                })
                raise

            trace.append("verification_read_admitted", {
                "assignment_ref": assignment.assignment_ref, "goal_id": goal.goal_id,
                "request": admitted.request.model_dump(mode="json"),
                "purpose": read.purpose,
                "sampling_intent": action.sampling_intent,
                "material_gap": action.material_gap,
                "expected_outcomes": [row.model_dump(mode="json")
                                      for row in action.expected_outcomes],
            })
            await commit_read(
                admitted, verifier_role, verifier_seconds(), assignment=assignment, host=host,
            )
            assert read_feedback is not None
            verifier_feedback = read_feedback
            return verifier_feedback

        def inspect_verifier(action: EvidenceAction) -> bool | str:
            assert verifier_access is not None
            if verifier_access.reuse_delivered_read(action):
                return "EVIDENCE_WINDOW_ALREADY_DELIVERED"
            prior_spans = verifier_access.used_spans.copy()
            progress = verifier_access.execute(action)
            host.note_spans(assignment, verifier_access.used_spans)
            return verifier_access.rejection_code or (
                progress or verifier_access.used_spans != prior_spans
            )

        def persist_formal_material(tx: DomainTransaction) -> None:
            persist_material(tx, case.case_id, assembly.observations, ledger)

        def publish_formal_observations() -> None:
            known = {row.observation_id for row in committed_observations}
            rows = tuple(row for row in assembly.observations.all_for_case(case.case_id)
                         if row.observation_id not in known)
            if rows:
                trace.append("verification_formal_observation", {
                    "assignment_ref": assignment.assignment_ref,
                    "observation_refs": [row.observation_id for row in rows],
                }, commit=persist_formal_material)
                committed_observations.extend(rows)

        def remaining_case_resources() -> dict[str, int]:
            local = host.remaining_budget(assignment)
            return {
                resource.value: budget.available(resource) + local.get(resource.value, 0)
                for resource in budget.limits
            }

        def check_verifier_dispatch() -> None:
            host.authorize_turn(assignment)
            check_verifier_context()
            if verifier_seconds() <= 0:
                raise TimeoutError

        def authorize_verifier_model_call() -> None:
            check_verifier_dispatch()
            if host.remaining_budget(assignment).get(BudgetResource.LLM_CALL.value, 0) <= 0:
                raise BudgetExceeded(BudgetResource.LLM_CALL.value)

        def charge_verifier_model_call() -> None:
            authorize_verifier_model_call()
            host.charge_model_call(assignment)

        if verifier_access is not None:
            verifier_access.relations = lambda: verifier_relations(verifier_findings())
            verifier_access.reasoning_graph = lambda refs: reasoning_graph(
                verifier_pack(), refs=refs, assignment=assignment, host=host,
            )
        discard_feedback = verifier_access.discard_feedback if verifier_access else lambda: None
        planner = ModelVerificationPlanner(
            model, assignment, host.runtime, context,
            record=trace.append,
            evidence_input=verifier_access.take_feedback if verifier_access else lambda: None,
            evidence_delivered=note_verifier_delivery,
            carried_windows=(
                verifier_access.carried_windows
                if verifier_access is not None else lambda _: []
            ),
            charge_carried_windows=(
                verifier_access.dispatch_carried_windows if verifier_access else lambda *_: None
            ),
            evidence_prepare=(
                verifier_access.prepare_delivery if verifier_access
                else lambda feedback, *_: feedback
            ),
            evidence_dispatch=(
                verifier_access.dispatch_redelivery if verifier_access else lambda _: None
            ),
            evidence_cleanup=discard_feedback,
            refresh_context=verifier_pack,
            authorize_model_call=authorize_verifier_model_call,
            check_dispatch=check_verifier_dispatch,
            before_model_call=charge_verifier_model_call,
            remaining_assignment_resources=lambda: host.remaining_budget(assignment),
            remaining_seconds=verifier_seconds,
            candidate_interpretations=lambda: tuple(goal_interpretations().values())[:12],
            remaining_case_resources=remaining_case_resources,
            read_targets=lambda: host.executable_read_targets(assignment),
            formal_requested=call.requested_operation is not None,
        )
        # Material identity is used for progress accounting only. Admission
        # and A.3 applicability continue to use their original authority IDs.
        material_keys: dict[tuple[str, str], str] = {}

        def material_identity(ref: str, origin: str) -> str:
            key = (ref, origin)
            if key not in material_keys:
                material_keys[key] = progress_material_key(ref, origin)
            return material_keys[key]

        def progress_material_key(ref: str, origin: str) -> str:
            if evidence := ledger.get(ref):
                return dumps((
                    evidence.subject_key, evidence.fact, evidence.coverage.model_dump(mode="json"),
                    evidence.capability, evidence.parser_version, evidence.semantic_model_version,
                    evidence.source_config_digest, evidence.version.config_epoch,
                    evidence.version.state_epoch, evidence.version.version_scope,
                ), sort_keys=True)
            span = verifier_access.visible_span(ref) if verifier_access and ref != origin else None
            source = next((row for row in reversed(committed_observations)
                           if row.observation_id == origin), None)
            if span is None or source is None or source.request is None:
                return ref
            request = diagnosis_read_key(source.request, ContextEpochs(
                config_epoch=source.payload.get("config_epoch"),
                state_epoch=source.payload.get("state_epoch"),
            ))
            return repr((request, span.stream, span.start_byte, span.end_byte, span.slice_digest))

        last_plan_records: tuple[AssessmentRecord, ...] = ()
        last_goal_analysis = None

        last_findings: tuple[VerificationFinding, ...] = ()

        def checkpoint_verification_progress() -> None:
            nonlocal last_plan_records, last_goal_analysis, last_findings
            records = host.assessments(assignment)
            analysis = host.goal_analysis(assignment)
            findings = assembly.findings.all()
            if (records == last_plan_records and analysis == last_goal_analysis
                    and findings == last_findings):
                return
            checkpoint = capture_checkpoint(records, "CHECKPOINT")
            event = (
                "verification_finding_committed" if findings != last_findings
                else "verification_assessment_committed"
            )
            binding = {"assignment_ref": assignment.assignment_ref, "goal_id": goal.goal_id}
            try:
                trace.append(
                    event,
                    {
                        **binding,
                        "finding_refs": list(checkpoint.finding_claims),
                        "assessment_refs": [record.assessment_id for record in records],
                        "storage": "SQLITE" if store is not None else "IN_MEMORY",
                        "obligations": [
                            row.model_dump(mode="json") for row in host.obligations(assignment)
                        ],
                    },
                    commit=lambda tx: persist_verification(tx, checkpoint, None),
                    authority=checkpoint.model_dump(mode="json", exclude={"knowledge"}),
                )
            except Exception as error:
                try:
                    trace.append("verification_persistence_error", {
                        **binding, "operation": event, "error_type": type(error).__name__,
                    })
                except Exception as audit_error:
                    error.add_note(f"Could not record persistence error: {type(audit_error).__name__}")
                raise RuntimeError("VERIFICATION_PERSISTENCE_ERROR") from error
            if verifier_access is not None:
                verifier_access.assessment_windows_committed({
                    ref for record in records for ref in record.grounding_span_refs
                })
            last_plan_records = records
            last_goal_analysis = analysis
            last_findings = findings

        worker = HypothesisVerificationAgent(
            planner=planner, host=host, gateway=assembly.gateway,
            interpreter=interpreter, max_rounds=max_rounds, retry_rejected_claims=True,
            inspect_evidence=inspect_verifier if verifier_access else None,
            investigate=investigate, publish_observation=publish_formal_observations,
            formal_requested=call.requested_operation is not None,
            material_identity=material_identity,
            commit_verification_progress=checkpoint_verification_progress,
            record_action=trace.append,
            check_action_context=check_verifier_context,
            close_evidence=discard_feedback,
        )

        def persist_verification(
            tx: DomainTransaction, checkpoint: EpistemicCommit, report: VerificationReport | None,
        ) -> None:
            if verifier_access is not None and checkpoint.termination == "CHECKPOINT":
                require_current_read_context(tx, ())
                verifier_access.commit_assessment_windows(tx, {
                    ref for record in checkpoint.records for ref in record.grounding_span_refs
                })
            persist_formal_material(tx)
            persist_budget(tx)
            tx.register_relations(
                case.case_id, assembly.host.relations,
                expected_revision=tx.network_view(case.case_id).revision,
            )
            for finding in assembly.findings.all():
                tx.append_finding(case.case_id, finding)
            checkpoint.validate_commit(tx, report)

        def capture_checkpoint(
            records: tuple[AssessmentRecord, ...], termination: Literal[
                "REPORTED", "INTERRUPTED", "CHECKPOINT",
            ],
        ) -> EpistemicCommit:
            now = host.now()
            return EpistemicCommit(
                assignment=assignment, task=case.task,
                hypothesis_revisions=dict(hypothesis_bindings[assignment.assignment_ref]),
                interpretation_revisions={
                    row["ref"]: row["revision"] for row in epistemic.interpretations()
                },
                epochs=epochs, freshness_seconds=read_wall_time_seconds,
                context=replace(aggregation_context(records, now), findings=()), records=records,
                goal_analysis=host.goal_analysis(assignment),
                goal_analysis_history=host.goal_analysis_history(assignment),
                finding_claims={
                    finding.finding_id: claim for finding in assembly.findings.all()
                    if (claim := host.claim_for_finding(finding.finding_id)) is not None
                },
                obligations=host.obligations(assignment),
                knowledge=tuple(
                    KnowledgeProjection.capture(item)
                    for item in verifier_skills.historical_slices()
                ),
                knowledge_deliveries=tuple(knowledge_deliveries),
                visible_observation_refs=tuple(row.observation_id for row in visible_rows()),
                available_resources={key.value: budget.available(key) for key in budget.limits},
                committed_at=now, termination=termination,
            )

        def commit(report: VerificationReport | None, interruption: str | None) -> None:
            nonlocal network_context, archive_failed
            checkpoint = capture_checkpoint(
                host.assessments(assignment), "REPORTED" if report else "INTERRUPTED",
            )

            def persist_checkpoint(tx: DomainTransaction) -> None:
                persist_verification(tx, checkpoint, report)

            omitted = {"knowledge", "records"} if report else {"knowledge"}
            authority = checkpoint.model_dump(mode="json", exclude=omitted)
            if report is None:
                trace.append(
                    "verification_interrupted",
                    {
                        "assignment_ref": assembly.assignment.assignment_ref,
                        "reason_code": interruption,
                        "obligations": [
                            item.model_dump(mode="json")
                            for item in assembly.host.obligations(assembly.assignment)
                        ],
                    },
                    commit=persist_checkpoint, authority=authority,
                )
                return
            trace.append(
                "verification_report", report.model_dump(mode="json"),
                commit=persist_checkpoint, authority=authority,
            )
            completed_reports[goal.goal_id] = report
            epistemic_commits.append(checkpoint)
            historical_findings.update(
                (finding.finding_id, finding) for finding in assembly.findings.all()
            )
            rows = assembly.observations.all_for_case(case.case_id)
            committed_ids = {row.observation_id for row in committed_observations}
            committed_observations.extend(
                row for row in rows if row.observation_id not in committed_ids
            )
            archive_failed |= any(row.raw_archive_status == "FAILED" for row in rows)
            network_context = register_relations(network_context, assembly.host.relations).view
            pairs: dict[str, tuple[AtomicClaim, VerificationFinding]] = {}
            for ref in report.current_finding_refs:
                claim = assembly.host.claim_for_finding(ref)
                finding = assembly.findings.get(ref)
                if claim is not None and finding is not None:
                    pairs[finding.claim_id] = (claim, finding)
            for claim, finding in pairs.values():
                def applies(claim=claim, finding=finding) -> bool:
                    return bool(assembly.host.current_findings(
                        assembly.assignment, ((claim, finding),)
                    ))

                if applies():
                    current[finding.claim_id] = (claim, finding, applies)
            answered = report.status is GoalResolutionStatus.ANSWERED
            resolved_goal = None
            if answered:
                findings = [
                    finding
                    for _, finding in current_pairs()
                    if finding.finding_id in report.finding_refs
                ]
                required = assembly.host.required_claim_ids(assembly.assignment)
                if (
                    required
                    and not report.unresolved_conditions
                    and required <= {finding.claim_id for finding in findings}
                ):
                    reusable = report.model_copy(
                        update={
                            "finding_refs": tuple(finding.finding_id for finding in findings),
                            "current_finding_refs": tuple(
                                finding.finding_id for finding in findings
                            ),
                            "evidence_refs": tuple(
                                sorted(
                                    {ref for finding in findings for ref in finding.evidence_refs}
                                )
                            ),
                        }
                    )
                    answered_goals[key] = (reusable, active_evidence_ids())
                    if (
                        call.requested_operation is not None and addressed
                        and all(
                            host.required_claims_address_question(assignment, cu.ref)
                            for cu in addressed
                        )
                    ):
                        resolved_goal = (
                            scope.revision,
                            tuple(
                                sorted(
                                    stable_claim_id(
                                        case.case_id,
                                        current[ref][0].model_copy(
                                            update={"polarity": AssertionPolarity.POSITIVE}
                                        ),
                                    )
                                    for ref in required
                                )
                            ),
                        )
            if resolved_goal is not None and goal.critical_unknown_refs:
                # L4-P1：一条 Goal 被决定性回答 → 该 Goal 引用的关键未知判为
                # RESOLVED，并记录支撑 Finding（随后若被重新声明则回到 OPEN）。
                resolution_refs = tuple(
                    finding.finding_id for _, finding in current_pairs()
                    if finding.finding_id in report.finding_refs
                )
                trace.append("verification_cu_transition", {
                    "assignment_ref": report.assignment_ref,
                    "status": "RESOLVED", "finding_refs": list(resolution_refs),
                })
                epistemic.record_resolution(
                    cu_refs=goal.critical_unknown_refs, finding_refs=resolution_refs,
                    revision=goal.diagnosis_revision,
                )
            capability_reasons = tuple(
                sorted({code for code in report.reason_codes if code in CAPABILITY_GAP_CODES})
            )
            if (call.requested_operation is not None and resolved_goal is None
                    and capability_reasons and goal.critical_unknown_refs):
                # SDO-P0.2（审计 R-01）：这条 Goal 没能被回答，且原因是**能力缺口**
                # （无 Checker / Checker 执行异常 / 需求规则缺失 / 语义不支持）。
                # 这种情况下的"仍然 OPEN"是误导性的：OPEN 的语义是"还缺证据，
                # 再查可能解决"，而能力缺口在结构上无法通过继续取证解决。
                # 落 `BLOCKED` 并保留原因，让报告与结案准入看到真实未决理由
                # （`BLOCKED` 仍算未决，不放宽结案）。
                capability_reason = "; ".join(capability_reasons)
                trace.append("verification_cu_transition", {
                    "assignment_ref": report.assignment_ref,
                    "status": "BLOCKED", "reason": capability_reason,
                })
                epistemic.record_capability_block(
                    cu_refs=goal.critical_unknown_refs,
                    reason=capability_reason,
                    revision=goal.diagnosis_revision,
                )
            if report.agent_assessment is not None:
                completed_assessments[goal.goal_id] = (host, assignment)
                outcome = report.investigation.assessment_stop if report.investigation else None
                if call.requested_operation is None and outcome and outcome.kind != "RESOURCE":
                    # Bind the cache identity to the material visible after this
                    # assignment, including evidence the verifier just acquired.
                    # Later material changes still produce a different identity.
                    completed_context = pack()
                    completed_call = call.model_copy(update={"goal": call.goal.model_copy(update={
                        "evidence_refs": tuple(
                            row.evidence_id for row in completed_context.evidence_summary
                            if row.active and row.epoch_match is EpochMatch.MATCH
                        ),
                        "finding_refs": tuple(
                            row.finding.finding_id for row in completed_context.finding_summary
                        ),
                        "span_refs": tuple(
                            row.span_id for row in completed_context.retained_spans[:8]
                        ),
                    })})
                    completed_key = _goal_key(completed_call, completed_context)
                    completed_open_goals[completed_key] = (
                        report, active_evidence_ids(),
                        tuple(row.observation_id for row in committed_observations),
                        {resource: budget.available(resource) for resource in budget.limits},
                    )
            record_progress(
                resolved_goal=resolved_goal,
                new_material=(
                    report.investigation is not None
                    and report.investigation.material_progress_cycles > 0
                ),
                capability_gaps=tuple(
                    f"{call.requested_operation or 'OPEN_ASSESSMENT'}:{code}"
                    for code in capability_reasons
                ),
                outcome=(
                    "INVALID_REFERENCE"
                    if report.stop_reason == "CLAIMS_REJECTED" and report.reference_issues
                    else report.stop_reason
                ),
                turn=turn,
            )

        return VerificationWork(assembly.assignment, worker, commit)

    def required_stop() -> str | None:
        if archive_failed:
            return "RAW_OUTPUT_ARCHIVE_FAILED"
        if all(budget.available(resource) == 0 for resource in (
            BudgetResource.VERIFY_STEP, BudgetResource.NETWORK_READ, BudgetResource.SCOPE_PIVOT,
            BudgetResource.EVIDENCE_ACCESS,
        )):
            return "INVESTIGATION_BUDGET_EXHAUSTED"
        return "NO_PROGRESS" if no_progress >= MAX_NO_PROGRESS else None

    admission_state: dict[str, JsonValue] = {"consecutive_rejections": 0}

    def record_correction(payload: dict[str, JsonValue]) -> None:
        admission_state.update(payload)
        trace.append("diagnosis_correction", payload)

    general_knowledge: tuple[str, ...] = ()
    general_scoping: ScopingResult | None = None
    general_questions: list[JsonValue] = []
    general_question_result: QuestionInvestigationResult | None = None
    general_basis: set[str] = set()

    def note_general_delivery(feedback: object, invocation: str) -> None:
        nonlocal delivered_scoping_id
        if general_scoping is not None and general_scoping.delegation_id != delivered_scoping_id:
            trace.append("scoping_diagnosis_context", {
                "delegation_id": general_scoping.delegation_id,
                "case_revision": case.revision,
                "diagnosis_revision": int(invocation.removeprefix("diagnosis:")),
                "network_revision": network_context.revision,
                "invocation": invocation,
                "relation_refs": [row.relation_id for row in general_scoping.relations],
                "candidate_refs": [ref for ref, _ in result_candidates(scoping_result)]
                if scoping_result is not None else [],
                "observation_refs": list(general_scoping.observation_refs),
                "evidence_refs": list(general_scoping.evidence_refs),
                "span_refs": list(general_scoping.span_refs),
            })
            delivered_scoping_id = general_scoping.delegation_id
        if access is not None:
            access.delivered(feedback, invocation)
        if general_knowledge:
            trace.append("diagnosis_knowledge_delivered", {
                "invocation": invocation, "knowledge_refs": list(general_knowledge),
            })
        if general_questions:
            trace.append("diagnosis_question_context_delivered", {
                "invocation": invocation, "questions": general_questions,
            })
        if general_question_result is not None:
            delivered_question_results.add(general_question_result.link.action_ref)
            if (general_question_result.requires_disposition
                    and general_question_result.link.action_ref not in acknowledged_question_results):
                pending_question_results[general_question_result.link.question_ref] = (
                    general_question_result
                )
            if (
                general_question_result.link.action == "VERIFY" and question_report is not None
                and question_report.agent_assessment is not None
                and question_report.agent_assessment.status in {"SUPPORTED", "REFUTED"}
            ):
                refs = set(question_report.agent_assessment.basis_assessment_refs)
                for row in question_report.accepted_assessments:
                    if row.direct_goal_answer and row.assessment_id in refs:
                        delivered_direct_assessments[row.assessment_id] = (
                            question_report.goal_id, general_question_result.link.question_id,
                        )
            trace.append("diagnosis_question_result_delivered", {
                "invocation": invocation,
                "question_result": general_question_result.model_dump(mode="json"),
            })
        if access is not None and model_context is not None:
            general_basis.update(
                row.evidence_id for row in model_context.evidence_summary
                if row.active and row.epoch_match is not EpochMatch.MISMATCH
                and row.fact.get("kind") == "raw_cli"
                and access.delivered_answer_receipts(row.observation_id)
            )
        if model_context is not None and model_context.reasoning_graph is not None:
            delivered_claims.update(
                node.id for node in model_context.reasoning_graph.nodes if node.kind == "assessment_record"
            )
        delivered_question_basis.update(general_basis)
        if access is not None and isinstance(feedback, dict):
            if isinstance(graph := feedback.get("reasoning_graph"), dict):
                delivered_claims.update(
                    node["id"] for node in graph.get("nodes", [])
                    if node.get("kind") == "assessment_record"
                )
            retained = feedback.get("span")
            if isinstance(retained, dict) and isinstance(ref := retained.get("span_id"), str):
                if access.delivered_span(ref, substantive=True):
                    delivered_question_basis.add(ref)
            normalized = feedback.get("normalized_evidence")
            if isinstance(normalized, dict) and isinstance(ref := normalized.get("evidence_id"), str):
                if feedback.get("active") and feedback.get("epoch_match") != "HISTORICAL":
                    delivered_question_basis.add(ref)

    def carry_general_evidence(
        feedback: dict[str, JsonValue] | None, invocation: str,
    ) -> list[dict[str, JsonValue]]:
        if access is None or read_seconds() <= 0:
            return []
        windows = access.carried_windows(feedback, require_distinct_devices=True)
        access.dispatch_carried_windows(invocation, windows)
        return windows

    model_snapshot: tuple[int, int, str] | None = None
    model_context: ContextPack | None = None

    def model_input(context: ContextPack) -> JsonValue:
        nonlocal general_knowledge, general_scoping, general_questions, general_question_result, general_basis
        nonlocal model_snapshot, model_context
        model_context = context
        general_scoping = context.scoping_result
        general_question_result = context.question_result
        general_basis = {
            row.evidence_id for row in context.evidence_summary
            if row.active and row.epoch_match is not EpochMatch.MISMATCH
            and (row.fact.get("kind") != "raw_cli" or (
                access and access.delivered_answer_receipts(row.observation_id)
            ))
        } | {
            row.finding.finding_id for row in context.finding_summary
        } | {
            row.span_id for row in context.retained_spans
            if access is not None and access.delivered_span(row.span_id, substantive=True)
        }
        general_questions = [
            {"question_id": row.question_id, "ref": row.ref, "disposition": row.disposition}
            for row in context.epistemic_state.critical_unknowns
        ]
        general_knowledge = tuple(
            skill_state.canonical_ref(item) for item in context.knowledge_slices
        )
        if context.path_result is not None:
            path = context.path_result
            trace.append("diagnosis_path_context", {
                "delegation_id": path.delegation_id, "case_revision": case.revision,
                "completeness": path.completeness,
                "relation_refs": list(dict.fromkeys(
                    ref for chain in path.paths for hop in chain.hops for ref in hop.record_refs
                )),
                "gaps": [gap.reason for gap in path.gaps],
            })
        if context.read_feedback is not None:
            trace.append("diagnosis_read_context", {
                "case_revision": case.revision,
                "observation_id": context.read_feedback.observation_id,
                "visible_evidence_refs": [
                    row.evidence_id for row in context.evidence_summary
                    if row.observation_id == context.read_feedback.observation_id
                ],
            })
        decision = decision_input(context).model_dump(mode="json")
        model_snapshot = (case.revision, context.investigation_scope.revision, str(decision["evidence_version"]))
        for field in ("case_revision", "scope_revision", "evidence_version"):
            decision.pop(field, None)
        questions = context.epistemic_state.critical_unknowns
        latest = context.question_result
        decision["investigation_focus"] = {
            "pending_question_results": [{
                "question_ref": ref, "result_ref": pending.link.action_ref,
                "status": pending.status, "outcome": pending.outcome,
                "evidence_refs": list(pending.evidence_refs),
                "finding_refs": list(pending.finding_refs),
                "assessment_refs": list(pending.assessment_refs),
            } for ref, pending in pending_question_results.items()],

            "last_targeted_question": next((
                row.question for row in questions
                if latest is not None and row.question_id == latest.link.question_id
            ), None),
            "established_answers": [
                {"question_ref": row.ref, "question": row.question, "answer": row.answer,
                 "basis_refs": list(row.answer_basis_refs), "formal_status": row.status}
                for row in sorted(questions, key=lambda item: item.last_revision, reverse=True)
                if row.disposition == "ANSWERED"
            ][:4],
            "open_question_refs": [row.ref for row in questions if row.disposition == "OPEN"][:8],
            "applicable_direct_report_answers": [
                {"basis_ref": row.assessment_id, "question_ref": latest.link.question_ref,
                 "explanation": row.proposal.explanation, "limitations": list(row.proposal.limitations)}
                for row in question_report.accepted_assessments
                if row.direct_goal_answer and row.assessment_id in latest.assessment_refs
                and row.assessment_id in question_report.agent_assessment.basis_assessment_refs
            ] if (
                latest is not None and question_report is not None
                and question_report.agent_assessment is not None
                and question_report.agent_assessment.status in {"SUPPORTED", "REFUTED"}
            ) else [],
        }
        current_stalls = [
            record for (scope_key, _), record in stalled_actions.items()
            if scope_key == stall_scope()
        ]
        if current_stalls:
            decision["stalled_investigations"] = {
                "actions": list[JsonValue](current_stalls[-8:]),
                "devices": list(stalled_devices),
                "alternative_targets": list[JsonValue](stall_alternatives()),
                "next_step": stall_guidance(),
            }
        allowed_reads = sorted(
            case.task.allowed_operations & capabilities.operations - case.task.denied_operations
        )
        read_unavailable = (
            "RAW_OUTPUT_ARCHIVE_FAILED" if archive_failed else
            "NETWORK_READ_BUDGET_EXHAUSTED" if budget.available(BudgetResource.NETWORK_READ) == 0 else
            "NO_AUTHORIZED_READ_OPERATION" if not allowed_reads else None
        )
        verification_devices = sorted(
            set(context.investigation_scope.observation_targets) & case.task.readable_devices
            - case.task.denied_read_devices
        )
        decision["action_availability"] = {
            "VERIFY_OPEN": {
                "available": bool(verification_devices and not archive_failed
                                  and budget.available(BudgetResource.LLM_CALL) > 1),
                "target_devices": verification_devices,
            },
            "authorized_network_operations": allowed_reads if read_unavailable is None else [],
            "network_read_unavailable_reason": read_unavailable,
            "remaining_network_reads": budget.available(BudgetResource.NETWORK_READ),
            "remaining_formal_verification_steps": budget.available(BudgetResource.VERIFY_STEP),
        }
        return decision

    async def initialize_scoping() -> None:
        if initial_scoping is None:
            return
        devices = tuple(sorted(d for d in scope.observation_targets if case.task.can_read(d)))[:12]
        if (
            not devices or not case.task.allowed_operations - case.task.denied_operations
            or archive_failed or budget.available(BudgetResource.NETWORK_READ) == 0
        ):
            trace.append("initial_scoping_skipped", {
                "reason": "RAW_OUTPUT_ARCHIVE_FAILED" if archive_failed else "NO_SAFE_READ_SCOPE",
                "scope_revision": scope.revision,
            })
            return
        goal = ScopingGoal(
            mode="INITIAL_SCOPE",
            objective="Establish the initial network context for the reported symptoms.",
            known_objects=tuple(
                ObjectRef(object_type=ObjectType.DEVICE, identity={"device": name})
                for name in devices
            ),
            structural_unknowns=("Which observed dependencies and runtime state bear on the reported symptoms?",),
            expected_result="Give a source-backed starting point and identify remaining gaps.",
            boundary_devices=devices,
        )
        await run_scoping_pass(goal, limits=initial_scoping)

    try:
        if access is not None:
            access.reasoning_graph = lambda refs: reasoning_graph(pack(), refs=refs)
        await initialize_scoping()
        verifier_tool = VerifyHypothesisTool(authorize)

        async def execute_verification(
            action: VerifyOpenAction | VerifyFormalAction,
        ) -> VerificationReport:
            nonlocal question_report
            if pending_verification is None or pending_verification[0].action != action:
                raise ContractViolation("VERIFICATION_TURN_NOT_COMMITTED")
            call = pending_verification[0].verify_call
            assert call is not None
            link = question_action
            report = await verifier_tool(call)
            question_report = None
            if link is not None and link.action == "VERIFY":
                question_report = report
                related = QuestionInvestigationResult(
                    link=link,
                    outcome="EXECUTED" if report.rounds or report.reused_goal_ref else "REJECTED",
                    status=report.status.value,
                    error_code=report.stop_reason,
                    observation_refs=report.observation_refs,
                    evidence_refs=report.evidence_refs,
                    span_refs=report.span_refs,
                    finding_refs=report.current_finding_refs,
                    assessment_refs=report.current_assessment_refs,
                    requires_disposition=True,
                )
                trace.append("diagnosis_verification_feedback", {
                    "goal_id": report.goal_id,
                    "question_result": related.model_dump(mode="json"),
                })
                record_question_result(related)
            return report

        stop = await GeneralDiagnosisAgent(model).run(
            context_pack=lambda: (context := pack()).model_copy(update={
                "reasoning_graph": reasoning_graph(context) if completed_assessments else None,
            }),
            verify_hypothesis=execute_verification,
            verification_operations=verification_operations,
            revise_scope=review_scope,
            read_network=execute_read,
            read_cli=execute_cli_read,
            load_skill=execute_load_skill,
            inspect_evidence=inspect_evidence,
            delegate_scoping=delegate_scoping,
            evidence_input=access.take_feedback if access else lambda: None,
            evidence_delivered=note_general_delivery,
            carry_evidence=carry_general_evidence,
            review_turn=review_turn,
            required_stop=required_stop,
            committed_hypothesis_refs=lambda: sorted(known_hypotheses),
            delivered_hypothesis_findings=lambda: delivered_question_basis,
            record_correction=record_correction,
            decision_input=model_input,
        )
    except Exception as exc:
        if formal_result is not None:
            raise
        # Keep the first engineering failure if SQLite also cannot record it.
        try:
            persist_failure(exc)
        except (SQLiteError, ContractViolation):
            raise exc from None
        return CaseRunResult(
            case_id=case.case_id,
            status=CaseStatus.FAILED,
            rendered_answer=f"FAILED: {exc}",
            diagnosis_trace=tuple(trace.events),
        )

    status = (
        CaseStatus.COMPLETED if formal_result is not None else
        CaseStatus.FAILED if stop.code == "SUPERVISOR_MODEL_FAILED" else CaseStatus.ABSTAINED
    )

    def persist_stop(tx: DomainTransaction) -> None:
        persist_material(tx, case.case_id, InMemoryObservationStore(), ledger)
        persist_budget(tx)
        tx.replace(case.advance(status), expected_revision=case.revision)

    final_pack = pack()
    _final_epistemic = current_epistemic()
    _l5_input = decision_input(
        final_pack, category=stop.decision, turn=approved_turn if formal_result else None,
    )
    if formal_result is not None:
        _l5_input = _l5_input.model_copy(update={
            "conclude_eligible": True,
            "note": "Conclusion accepted by Host; checks record the pre-admission projection.",
        })
    _hypotheses_json = [
        {
            **h.model_dump(mode="json"),
            "knowledge_refs": list(
                epistemic._hypotheses[h.ref].current.knowledge_refs
                if h.ref in epistemic._hypotheses else ()
            ),
        }
        for h in _final_epistemic.hypotheses
    ]
    open_assessments = [
        {
            "assessment": assessment.model_dump(mode="json"),
            "hypothesis_refs": list(source_assignment.goal.hypothesis_refs),
            "binding_current": all(
                any(row.ref == ref and row.last_revision == revision
                    for row in _final_epistemic.hypotheses)
                for ref, revision in hypothesis_bindings[source_assignment.assignment_ref]
            ),
            "goal_analysis_history": [
                row.model_dump(mode="json")
                for row in assessment_host.goal_analysis_history(source_assignment)
            ],
            "historical_status": (
                report.agent_assessment.status if report.agent_assessment else None
            ),
            "historical_stop": (
                report.investigation.assessment_stop.model_dump(mode="json")
                if report.investigation and report.investigation.assessment_stop else None
            ),
        }
        for goal_ref, (assessment_host, source_assignment) in completed_assessments.items()
        if (assessment := assessment_host.assessment_projection(source_assignment)) is not None
        and (report := completed_reports.get(goal_ref)) is not None
    ]
    _spans_json = [span.model_dump(mode="json") for span in (access.spans(limit=None) if access else ())]
    _interps_json = [
        row for row in epistemic.interpretations()
        if epistemic.interpretation_is_current(row["ref"], row["revision"])
    ]
    projected_knowledge = {
        skill_state.canonical_ref(item): item for item in skill_state.historical_slices()
    }
    for checkpoint in epistemic_commits:
        for item in checkpoint.knowledge:
            projected_knowledge.setdefault(item.ref, item.slice)
    _knowledge_json = [item.model_dump(mode="json") for item in projected_knowledge.values()]
    finding_claims = {ref: claim for checkpoint in epistemic_commits
                      for ref, claim in checkpoint.finding_claims.items()}
    final_finding_refs = {row.finding.finding_id for row in final_pack.finding_summary}
    _explanation_graph = build_explanation_graph(
        case_id=case.case_id,
        revision=scope.revision,
        evidence_version=_l5_input.evidence_version,
        hypotheses=_hypotheses_json,
        critical_unknowns=[u.model_dump(mode="json") for u in _final_epistemic.critical_unknowns],
        findings=[
            {
                "finding_id": item.finding.finding_id,
                "claim_id": item.finding.claim_id,
                "assertion_truth": item.finding.assertion_truth.value,
                "evidence_refs": list(item.finding.evidence_refs),
                # 判据所需的三项**必须**一起传：少了它们，投影只能退回"只看真值"，
                # 而这正是审计 R-02 指出的"图谱与准入判据不一致"的根因。
                "epoch_match": item.epoch_match.value,
                "unavailable_evidence_refs": list(item.unavailable_evidence_refs),
                "checker_id": item.finding.checker_id,
                "checker_version": item.finding.checker_version,
            }
            for item in final_pack.finding_summary
        ] + [
            {**finding.model_dump(mode="json"), "epoch_match": "MISMATCH"}
            for ref, finding in historical_findings.items() if ref not in final_finding_refs
        ],
        evidence=[
            record.model_dump(mode="json") for record in ledger.all_for_case(case.case_id)
        ],
        spans=_spans_json,
        interpretations=_interps_json,
        knowledge_slices=_knowledge_json,
        knowledge_resolver=lambda ref: ref if ref in projected_knowledge
        else skill_state.resolve_knowledge_ref(ref),
        observations=[row.model_dump(mode="json") for row in committed_observations],
        assessment_records=(row for entry in epistemic_commits for row in entry.records),
        open_assessments=open_assessments,
        interpretation_history=epistemic.interpretation_history.values(),
        current_interpretations=frozenset(
            (row["ref"], row["revision"]) for row in _interps_json
        ),
        assessment_interpretation_revisions={
            row.assessment_id: entry.interpretation_revisions
            for entry in epistemic_commits for row in entry.records
        },
        finding_claims=finding_claims,
    )
    _reasoning = build_reasoning_state(
        case_id=case.case_id,
        config_epoch=epochs.config_epoch or "",
        trace_events=trace.events,
        hypotheses=_hypotheses_json,
    )

    # 终结 ref 与图谱支撑边**共用同一判据**（`decisive_finding_ids`）：此前这里
    # 只看 `assertion_truth ∈ TERMINAL_TRUTHS`，与投影、与结案准入各有一套条件，
    # 于是同一个 Finding 可能"在 terminal_refs 里算终结、在图里不算支撑"（R-02）。
    terminal_refs = decisive_finding_ids(final_pack.finding_summary)
    fallback_blockers = {
        ref for row in _l5_input.hypotheses for ref in row.necessary_unknown_refs
    } & {row.ref for row in _l5_input.unresolved_critical_unknowns}
    blocking_refs = (
        approved_turn.action.blocking_unknown_refs
        if approved_turn and isinstance(approved_turn.action, AbstainAction)
        else tuple(sorted(fallback_blockers))
    )
    partial: dict[str, JsonValue] = {
        "decision_stop_code": (
            stop.code if approved_turn and isinstance(approved_turn.action, (ConcludeAction, AbstainAction)) else None
        ),
        "candidate_localizations": {
            item.ref: item.most_specific_localization
            for item in _l5_input.hypotheses if item.most_specific_localization
            and item.explanation_status != "CONTRADICTED"
        },
        "candidate_hypotheses": [
            item.ref for item in _l5_input.hypotheses if item.explanation_status != "CONTRADICTED"
        ],
        "current_findings": {
            row.finding.finding_id: row.finding.assertion_truth.value
            for row in final_pack.finding_summary
        },
        "localization_support": {
            item.ref: [ref for ref in item.supported_findings if ref in terminal_refs]
            for item in _l5_input.hypotheses
        },
        "open_critical_unknowns": cast(
            list[JsonValue],
            [item.model_dump(mode="json") for item in _l5_input.unresolved_critical_unknowns],
        ),
        "blocking_unknown_refs": [ref for ref in blocking_refs],
        "follow_up": (
            approved_turn.action.follow_up
            if approved_turn and isinstance(approved_turn.action, AbstainAction) else None
        ),
        "candidate_interpretations": cast(list[JsonValue], _interps_json),
        "supporting_spans": cast(list[JsonValue], _spans_json),
        "used_knowledge": cast(
            list[JsonValue],
            [
                {
                    "skill_id": ks["skill_id"],
                    "skill_version": ks["skill_version"],
                    "section_id": ks["section_id"],
                    "content_digest": ks["content_digest"],
                    "applicability_status": ks["applicability_status"],
                }
                for ks in _knowledge_json
            ],
        ),
        "verified_claims": cast(list[JsonValue], sorted(terminal_refs)),
        "verified_claim_details": [
            {
                "claim": claim.model_dump(mode="json"),
                **finding.model_dump(mode="json"),
                "applicability": "CURRENT",
            }
            for claim, finding in current_pairs() if finding.finding_id in terminal_refs
        ],
        "open_assessments": cast(list[JsonValue], open_assessments),
        "competing_hypotheses": [
            [item.ref, other]
            for item in _l5_input.hypotheses
            for other in item.alternative_to
        ],
        "explanation_graph_summary": {
            "nodes": len(_explanation_graph.nodes),
            "edges": len(_explanation_graph.edges),
            "source_observation_count": _explanation_graph.source_observation_count,
        },
        "certainty_disclaimer": _build_certainty_disclaimer(
            stop_code=stop.code,
            stop_reason=stop.reason,
            unresolved_unknowns=_l5_input.unresolved_critical_unknowns,
            trace_events=trace.events,
            observations=final_pack.observation_summary,
            competing_hypotheses=bool(
                [item.ref for item in _l5_input.hypotheses if item.explanation_status != "CONTRADICTED"][1:]
                or [
                    (item.ref, other)
                    for item in _l5_input.hypotheses
                    for other in item.alternative_to
                ]
            ),
            has_terminal_findings=bool(terminal_refs),
            archive_failed=archive_failed,
        ),
    }
    if _l5_input.unresolved_critical_unknowns and not partial["follow_up"]:
        partial["follow_up"] = (
            "Resolve the remaining decision-relevant conditions before repair analysis."
        )
    trace.append(
        "diagnosis_stopped",
        {
            "reason": stop.reason,
            "status": status.value,
            "stop_code": stop.code,
            "partial_diagnosis": partial if status is CaseStatus.ABSTAINED else None,
            "consecutive_no_progress": no_progress,
            "consecutive_rejections": admission_state["consecutive_rejections"],
            "verification_budget_used": {key.value: value for key, value in budget.used.items()},
            "verification_budget_limits": {
                key.value: value for key, value in budget.limits.items()
            },
            # L4-P1：收口时把持久认识状态落到审计（假设生命周期 + CU 决议）。
            "epistemic_state": _final_epistemic.model_dump(mode="json"),
            # L4-P3：E–C–H 投影、解释审计容器、L5 输入准备。
            "reasoning_state": reasoning_state_projection(_reasoning),
            "explanation_graph": _explanation_graph.model_dump(mode="json"),
            "l5_input": _l5_input.model_dump(mode="json"),
        },
        commit=persist_stop if formal_result is None else persist_budget,
    )
    return CaseRunResult(
        case_id=case.case_id,
        status=status,
        diagnosis_ref=(f"diagnosis-result:{case.case_id}" if formal_result
                       else f"diagnosis-trace:{case.case_id}"),
        diagnosis_result=formal_result,
        partial_diagnosis=partial if status is CaseStatus.ABSTAINED else None,
        rendered_answer=(
            render_diagnosis_result(formal_result, case.task.output_spec, case.task)
            if formal_result else render_diagnosis_stop(status, stop.reason, partial)
        ),
        context_pack=final_pack,
        diagnosis_trace=tuple(trace.events),
    )
