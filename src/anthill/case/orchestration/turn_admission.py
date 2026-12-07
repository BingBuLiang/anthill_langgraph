"""Case-side authority and persistence for the diagnosis supervisor's tools."""

from collections.abc import Callable, Collection, Iterable, Mapping
from copy import deepcopy
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from functools import partial
from typing import Protocol

from pydantic import JsonValue, ValidationError

from anthill.case.evidence_access import EvidenceAccess
from anthill.case.orchestration.cognition import (
    CognitionUpdate, GRAPH_UPDATE_TYPES, commit_cognition, note_claim_delivery,
)
from anthill.case.orchestration.action_executor import DiagnosisActionExecutor
from anthill.case.orchestration.context_projector import (
    DiagnosisContextProjector,
)
from anthill.case.orchestration.decision_admission import (
    admit_conclusion,
    evidence_version,
)
from anthill.case.orchestration.diagnosis_read import (
    DiagnosisReadAlreadyObserved,
)
from anthill.case.orchestration.dynamic_scoping import (
    derive_path_goal,
    scoping_goal_key,
    validate_scoping_goal,
)
from anthill.case.orchestration.epistemic_state import (
    topology_citation_pins,
    HypothesisSnapshot,
)
from anthill.case.orchestration.progress import ProgressAndStallTracker
from anthill.case.orchestration.read_coordinator import (
    DiagnosisReadCoordinator,
)
from anthill.case.orchestration.read_coordinator import (
    _cli_admission_issue as _cli_admission_issue,
)
from anthill.case.orchestration.reasoning_update import bind_decision_refs, bind_reasoning_update
from anthill.case.orchestration.session import DiagnosisSession
from anthill.case.policies.fault_targets import (
    ensure_hypothesis_fault_targets,
    excluded_fault_targets_named,
)
from anthill.case.orchestration.report_admission import report_matches_delivery, report_wire, require_independent_reports
from anthill.case.references import ReferenceIssue, resolve_assessment
from anthill.case.sqlite_store import DomainTransaction
from anthill.contracts.case import CaseRecord, SymptomType, TaskContract
from anthill.contracts.cognition import Producer
from anthill.contracts.context_pack import (
    ContextEpochs,
    ContextPack,
    EpochMatch,
    QuestionInvestigationResult,
)
from anthill.contracts.diagnosis import (
    DiagnosisResult,
)
from anthill.contracts.enums import (
    ObservationStatus,
    BudgetResource,
    CaseStatus,
    DiagnosisDecision,
    TruthValue,
)
from anthill.contracts.errors import (
    BudgetExceeded,
    ContractViolation,
    PermissionDenied,
    UnsupportedCapability,
)
from anthill.contracts.evidence import EvidenceRecord
from anthill.contracts.evidence_access import (
    EvidenceQuote,
    SearchEvidenceAction,
)
from anthill.contracts.goals import (
    VerificationGoalProposal,
)
from anthill.contracts.paths import PathGoal, PathResult
from anthill.contracts.scopes import InvestigationScope
from anthill.contracts.scoping import (
    ScopingGoal,
)
from anthill.diagnosis.agents.exceptions import ModelCallFailed
from anthill.diagnosis.general_diagnosis.supervisor import (
    AbstainAction,
    ConcludeAction,
    DelegateScopingAction,
    DiagnosisAction,
    DiagnosisProposal,
    DiagnosisTurn,
    Hypothesis,
    HypothesisAdmissionIssue,
    HypothesisUpdate,
    InspectEvidenceDiagnosisAction,
    LoadSkillDiagnosisAction,
    ReadCliDiagnosisAction,
    ReadNetworkDiagnosisAction,
    RecordReasoningAction,
    ReviseScopeAction,
    SubmitReasoningUpdate,
    FullMechanism,
    VerifyFormalAction,
    VerifyOpenAction,
    hypothesis_basis_sets,
    invalid_hypothesis_basis,
)
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.evidence.observations import InMemoryObservationStore
from anthill.network.raw_outputs import MAX_WINDOW_BYTES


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


def _sorted_json_list(values: Iterable[str]) -> list[JsonValue]:
    return [value for value in sorted(values)]


def _bind_interpretation_evidence_refs(
    turn: DiagnosisTurn,
    context: ContextPack,
    model_context: ContextPack,
    access: EvidenceAccess | None,
    *,
    delivered_evidence: Collection[str] | None = None,
) -> DiagnosisTurn:
    def visible(pack: ContextPack) -> set[str]:
        return {
            row.evidence_id
            for row in pack.evidence_summary
            if row.active and row.epoch_match is not EpochMatch.MISMATCH
        }

    eligible = (visible(context) & visible(model_context)
                if delivered_evidence is None else set(delivered_evidence))
    interpretations = []
    for item in turn.candidate_interpretations:
        misplaced = tuple(
            ref
            for ref in item.span_refs
            if ref in eligible and (access is None or not access.has_span(ref))
        )
        evidence = tuple(dict.fromkeys((*item.evidence_refs, *misplaced)))
        if not misplaced or len(evidence) > 12:
            interpretations.append(item)
            continue
        interpretations.append(
            item.model_copy(
                update={
                    "evidence_refs": evidence,
                    "span_refs": tuple(ref for ref in item.span_refs if ref not in misplaced),
                }
            )
        )
    return turn.model_copy(update={"candidate_interpretations": tuple(interpretations)})


def _span_reference_verdict(
    turn: DiagnosisTurn,
    context: ContextPack,
    access: EvidenceAccess | None,
    model_context: ContextPack | None = None,
    *,
    delivered_evidence: Collection[str] | None = None,
) -> _AdmissionVerdict | None:
    """Report inaccessible spans and suggest applicable delivered structured refs."""
    fields = [
        (f"{name}[{index}].span_refs", item.ref, item.span_refs)
        for name in ("hypotheses", "candidate_interpretations")
        for index, item in enumerate(getattr(turn, name))
    ]
    if turn.verification_goal is not None:
        fields.append(("verification_goal.span_refs", None, turn.verification_goal.span_refs))
    model_pack = model_context if model_context is not None else context
    model_evidence = {row.evidence_id: row for row in model_pack.evidence_summary}
    current_evidence = {row.evidence_id: row for row in context.evidence_summary}
    fields_with_errors: list[dict[str, JsonValue]] = []
    for field_path, owner_ref, refs in fields:
        if access is None:
            invalid = set(refs)
        elif delivered_evidence is not None and field_path.startswith("candidate_interpretations"):
            invalid = {ref for ref in refs if not access.delivered_span(ref, substantive=True)}
        else:
            invalid = {ref for ref in refs if not access.has_span(ref)}
        if invalid:
            known_evidence = invalid & model_evidence.keys()
            current = (invalid & set(delivered_evidence)) if delivered_evidence is not None else {
                ref
                for ref in known_evidence
                if (row := current_evidence.get(ref)) is not None
                and row.active
                and row.epoch_match is not EpochMatch.MISMATCH
                and model_evidence[ref].active
                and model_evidence[ref].epoch_match is not EpochMatch.MISMATCH
            }
            stale = {
                ref
                for ref in known_evidence
                if not model_evidence[ref].active
                or model_evidence[ref].epoch_match is EpochMatch.MISMATCH
                or (
                    (row := current_evidence.get(ref)) is not None
                    and (not row.active or row.epoch_match is EpochMatch.MISMATCH)
                )
            }
            fields_with_errors.append(
                {
                    "field_path": field_path,
                    "owner_ref": owner_ref,
                    "invalid_refs": _sorted_json_list(invalid),
                    "misplaced_evidence_refs": _sorted_json_list(current),
                    "stale_evidence_refs": _sorted_json_list(stale),
                }
            )
    if fields_with_errors:
        reason = "INVALID_SPAN_REFERENCE"
        first = fields_with_errors[0]
        model_spans = {row.span_id for row in model_pack.retained_spans}
        return _AdmissionVerdict(
            reason=reason,
            feedback={
                "stage": "HOST_ADMISSION",
                "code": reason,
                **first,
                "invalid_fields": fields_with_errors,
                "responsibility": "HOST" if access is None else "REFERENCE_ADMISSION",
                "reference_status": "ACCESS_UNAVAILABLE" if access is None else "NOT_ACCESSIBLE",
                "retryable": access is not None,
                "available_span_refs": _sorted_json_list(
                    row.span_id
                    for row in context.retained_spans
                    if row.span_id in model_spans
                    and access is not None
                    and access.has_span(row.span_id)
                ),
                "allowed_corrections": []
                if access is None
                else [
                    "Use retained raw span IDs in span_refs. For structured Evidence IDs, "
                    "use the owning object's evidence_refs where supported; otherwise omit "
                    "the reference or cite an exact quote in a basis field."
                ],
                "reason": (
                    "Evidence access is unavailable to the host."
                    if access is None
                    else "Span IDs must refer to accessible committed raw evidence spans."
                ),
                "committed": False,
            },
        )
    return None


class _HypothesisUpdateViolation(ContractViolation):
    def __init__(
        self, code: str, index: int, ref: str, field: str, reason: str, **details: JsonValue
    ):
        super().__init__(f"{code}: {ref}. {reason}")
        self.feedback = {
            "code": code,
            "field_path": f"hypotheses[{index}].{field}",
            "hypothesis_ref": ref,
            **details,
        }


def _bind_hypothesis_updates(
    proposal: DiagnosisProposal | DiagnosisTurn,
    previous: Mapping[str, HypothesisSnapshot],
    context: ContextPack,
    delivered_findings: Collection[str] | None = None,
    *,
    hypothesis_updates: tuple[HypothesisUpdate, ...] = (),
    claim_material: Mapping[str, tuple[str, ...]] | None = None,
    delivered_claims: Collection[str] = (),
    check_basis: Callable[[str, str, bool], None] | None = None,
    neutral_claim_refs: frozenset[str] = frozenset(),
    interpretation_refs: frozenset[str] = frozenset(),
    delivered_evidence: Mapping[str, EvidenceRecord] | None = None,
    report_evidence: Collection[str] = (),
    delivered_spans: Collection[str] = (),
) -> DiagnosisTurn:
    """Apply only explicit candidate edits, and retire inherited stale references."""
    visible_findings, available_basis, visible_evidence = hypothesis_basis_sets(
        context,
        delivered_findings,
        delivered_evidence,
    )
    current_evidence = (
        hypothesis_basis_sets(context, None)[2] if delivered_evidence is None
        else delivered_evidence.keys() | set(report_evidence)
    )
    claim_material = claim_material or {}
    visible_spans = {
        row.span_id
        for row in context.retained_spans
        if delivered_findings is None or row.span_id in delivered_findings
    }
    current_spans = {row.span_id for row in context.retained_spans}
    visible_spans.update(delivered_spans)
    current_spans.update(delivered_spans)
    unavailable = {
        row.ref: set(row.unavailable_assessment_basis)
        for row in getattr(context.epistemic_state, "hypotheses", ())
    }
    if isinstance(proposal, DiagnosisProposal):
        hypothesis_updates = proposal.hypotheses
    # Validate the entire batch before constructing any accepted updates.
    known_hypotheses = set(previous) | {update.ref for update in hypothesis_updates}
    for index, update in enumerate(hypothesis_updates):
        if "rivals" in update.model_fields_set:
            invalid = set(update.rivals) - known_hypotheses
            if update.ref in update.rivals:
                invalid.add(update.ref)
            if invalid:
                raise _HypothesisUpdateViolation(
                    "INVALID_HYPOTHESIS_RIVALS",
                    index,
                    update.ref,
                    "rivals",
                    "Rivals must reference other committed or same-batch hypotheses.",
                    invalid_refs=sorted(invalid),
                    available_rival_refs=sorted(known_hypotheses - {update.ref}),
                )
    hypotheses = []
    for index, update in enumerate(hypothesis_updates):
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
                "HYPOTHESIS_DESCRIPTION_REQUIRED",
                index,
                update.ref,
                missing[0],
                f"Supply {', '.join(missing)} for this hypothesis.",
                hypothesis_exists=prior is not None,
                missing_fields=missing,
            )
        if prior is not None and (
            " ".join(data.get("mechanism", "").split()) != " ".join(prior.mechanism.split())
            or set(data.get("fault_targets", ())) != set(prior.fault_targets)
        ):
            # Evidence belongs to the old hypothesis meaning, not just its stable ref.
            # Explicit supports/conflicts below may bind current evidence again.
            for field in (
                "evidence_refs",
                "span_refs",
                "knowledge_refs",
                "interpretation_refs",
                "interpretation_revisions",
                "basis_refs",
                "supports",
                "conflicts",
            ):
                data[field] = ()
            data["evidence_assessment"] = None
        lost_basis = False
        for field, available in (("evidence_refs", current_evidence), ("span_refs", current_spans)):
            original = data.get(field, ())
            data[field] = tuple(
                ref
                for ref in original
                if ref in available and ref not in unavailable.get(update.ref, ())
            )
            lost_basis |= len(data[field]) != len(original)
        current_basis = (
            visible_findings | current_evidence | current_spans | claim_material.keys() | interpretation_refs
        ) - unavailable.get(update.ref, set())
        if "basis_refs" in update.model_fields_set:
            for offset, ref in enumerate(update.basis_refs):
                field = f"hypotheses[{index}].basis_refs[{offset}]"
                if check_basis and ref not in interpretation_refs and ref not in visible_evidence:
                    check_basis(ref, field, True)
                if ref not in visible_evidence | visible_spans | available_basis | (
                    interpretation_refs | neutral_claim_refs
                ):
                    raise ReferenceIssue("HYPOTHESIS_BASIS", "NOT_FOUND", field, ref)
            data["basis_refs"] = tuple(dict.fromkeys(update.basis_refs))
        else:
            data["basis_refs"] = tuple(
                ref for ref in data.get("basis_refs", ()) if ref in current_basis | neutral_claim_refs
            )
        explicit_interpretations = set(update.basis_refs) & interpretation_refs
        for field in ("supports", "conflicts"):
            bindings = [
                item.model_copy(
                    update={
                        "basis_ids": tuple(ref for ref in item.basis_ids if ref in current_basis)
                    }
                )
                for item in data.get(field, ())
            ]
            lost_basis |= any(
                before.basis_ids != after.basis_ids
                for before, after in zip(data.get(field, ()), bindings, strict=True)
            )
            if field in update.model_fields_set and not getattr(update, field):
                lost_basis |= any(item.basis_ids for item in bindings)
                bindings = []
            for binding_index, item in enumerate(getattr(update, field)):
                refs = []
                for ref in item.basis_ids:
                    if ref.startswith("obs:"):
                        candidates = sorted(
                            row.evidence_id for row in (
                                context.evidence_summary if delivered_evidence is None
                                else delivered_evidence.values()
                            )
                            if row.observation_id == ref and row.evidence_id in visible_evidence
                        )
                        if len(candidates) > 1:
                            raise _HypothesisUpdateViolation(
                                "AMBIGUOUS_HYPOTHESIS_BASIS",
                                index,
                                update.ref,
                                field,
                                "Cite a specific delivered Evidence record for this observation.",
                                invalid_refs=[ref],
                                available_evidence_refs=candidates[:8],
                            )
                        if candidates:
                            ref = candidates[0]
                    refs.append(ref)
                if check_basis is not None:
                    for ref in refs:
                        if ref not in interpretation_refs and ref not in visible_evidence:
                            check_basis(
                                ref, f"hypotheses[{index}].{field}[{binding_index}].basis_ids", False,
                            )
                invalid = (
                    invalid_hypothesis_basis(
                        refs,
                        visible_findings,
                        available_basis,
                        visible_evidence,
                    )
                    - visible_spans
                    - interpretation_refs
                    - (claim_material.keys() & set(delivered_claims))
                )
                if invalid:
                    raise _HypothesisUpdateViolation(
                        "INVALID_HYPOTHESIS_BASIS",
                        index,
                        update.ref,
                        f"{field}.basis_ids",
                        "Cite delivered current Evidence, Findings, spans with content, or "
                        "grounded Claim refs from the reasoning graph.",
                        invalid_refs=sorted(invalid),
                    )
                explicit_interpretations.update(set(refs) & interpretation_refs)
                binding = item.model_copy(update={"basis_ids": tuple(dict.fromkeys(refs))})
                if all(row.identity != binding.identity for row in bindings):
                    bindings.append(binding)
                grounded = {basis for ref in refs for basis in claim_material.get(ref, ())}
                grounded.update(
                    basis
                    for row in context.finding_summary
                    if row.finding.finding_id in available_basis and row.finding.finding_id in refs
                    for basis in row.finding.evidence_refs
                )
                for ref_field, available in (
                    ("evidence_refs", current_evidence),
                    # A delivered assessment carries its own grounding. Copy only spans
                    # independently delivered to GDA into the GDA hypothesis snapshot.
                    ("span_refs", visible_spans),
                ):
                    explicit = visible_evidence if ref_field == "evidence_refs" else visible_spans
                    data[ref_field] = tuple(
                        dict.fromkeys(
                            (
                                *data[ref_field],
                                *(ref for ref in refs if ref in explicit),
                                *sorted(grounded & available),
                            ),
                        )
                    )
            data[field] = tuple(bindings)
        referenced = set(data["basis_refs"]) | {
            ref for binding in (*data["supports"], *data["conflicts"]) for ref in binding.basis_ids
        }
        data["interpretation_refs"] = tuple(sorted(referenced & interpretation_refs))
        data["bind_interpretation_refs"] = tuple(sorted(explicit_interpretations))
        data["interpretation_revisions"] = tuple(
            (ref, stamp) for ref, stamp in data.get("interpretation_revisions", ())
            if ref in data["interpretation_refs"]
        )
        if "necessary_question_refs" in update.model_fields_set:
            data["necessary_unknown_refs"] = tuple(dict.fromkeys((
                *data.get("necessary_unknown_refs", ()), *update.necessary_question_refs,
            )))
        directional = {"SUPPORTED", "REFUTED", "PROVISIONAL"}
        if "evidence_assessment" in update.model_fields_set:
            if update.evidence_assessment in directional and not any(
                item.basis_ids for item in (*data["supports"], *data["conflicts"])
            ):
                raise _HypothesisUpdateViolation(
                    "HYPOTHESIS_ASSESSMENT_REQUIRES_EVIDENCE",
                    index,
                    update.ref,
                    "evidence_assessment",
                    "Cite applicable evidence, leave the candidate unassessed, "
                    "or record UNDETERMINED.",
                    hypothesis_exists=prior is not None,
                )
            data["evidence_assessment"] = update.evidence_assessment
        elif lost_basis and data.get("evidence_assessment") in directional:
            data["evidence_assessment"] = None
        if "unknowns" in update.model_fields_set:
            data["unresolved_preconditions"] = update.unknowns
        if "rivals" in update.model_fields_set:
            data["alternative_to"] = tuple(dict.fromkeys(update.rivals))
        linked_open = any(
            update.ref in item.hypothesis_refs and item.disposition == "OPEN"
            for item in context.epistemic_state.critical_unknowns
        ) or any(update.ref in item.hypothesis_refs for item in proposal.critical_unknowns)
        data["explanation_status"] = (
            "CONTRADICTED"
            if data.get("evidence_assessment") == "REFUTED"
            and any(item.basis_ids for item in data["conflicts"])
            else "INCOMPLETE"
            if data.get("unresolved_preconditions")
            or data.get("necessary_unknown_refs")
            or linked_open
            else "ADEQUATE"
            if any(item.basis_ids for item in data["supports"])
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


def _review_turn(
    turn: DiagnosisTurn,
    *,
    context: ContextPack,
    task: TaskContract,
    known_hypotheses: set[str],
    required_stop: str | None,
    delivered_evidence: Collection[str] | None = None,
    report_evidence: Collection[str] = (),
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
        targets = {target for values in excluded_by_ref.values() for target in values}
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
    visible_evidence = set(delivered_evidence) if delivered_evidence is not None else {
        row.evidence_id
        for row in context.evidence_summary
        if row.active and row.epoch_match is not EpochMatch.MISMATCH
    }
    for index, hypothesis in enumerate(turn.hypotheses):
        if invalid_ev := _sorted_json_list(
            set(hypothesis.evidence_refs) - visible_evidence - set(report_evidence)
        ):
            reason = "INVALID_HYPOTHESIS_EVIDENCE_REFS: cite delivered current Evidence IDs"
            return _AdmissionVerdict(
                reason=reason,
                feedback={
                    "stage": "HOST_ADMISSION",
                    "code": "INVALID_HYPOTHESIS_EVIDENCE_REFS",
                    "field_path": f"hypotheses[{index}].evidence_refs",
                    "constraint": "DELIVERED_CURRENT_EVIDENCE_REFS",
                    "hypothesis_ref": hypothesis.ref,
                    "invalid_refs": invalid_ev,
                    "available_evidence_refs": _sorted_json_list(visible_evidence),
                    "allowed_corrections": [
                        "Use evidence_refs for delivered, applicable Evidence IDs. "
                        "Use span_refs for retained spans; use question_dispositions.basis_refs "
                        "for an observation whose raw window was delivered.",
                    ],
                    "committed": False,
                    "reason": reason,
                },
            )

    for index, interp in enumerate(turn.candidate_interpretations):
        if invalid_ev := _sorted_json_list(set(interp.evidence_refs) - visible_evidence):
            reason = "INVALID_INTERPRETATION_EVIDENCE_REFS"
            return _AdmissionVerdict(
                reason=reason,
                feedback={
                    "stage": "HOST_ADMISSION",
                    "code": reason,
                    "field_path": f"candidate_interpretations[{index}].evidence_refs",
                    "interpretation_ref": interp.ref,
                    "invalid_refs": invalid_ev,
                    "available_evidence_refs": _sorted_json_list(visible_evidence),
                    "reason": "Use active current Evidence IDs whose content was delivered.",
                    "committed": False,
                },
            )

    return None


class _ScopingAdmission(Protocol):
    @property
    def previous_delegations(self) -> dict[str, tuple[object, ...]]: ...

    @property
    def delivered_scoping_id(self) -> str | None: ...

    @delivered_scoping_id.setter
    def delivered_scoping_id(self, value: str | None) -> None: ...

    def scoping_snapshot(
        self,
        goal: PathGoal | None,
        path: PathResult | None = None,
    ) -> tuple[object, ...]: ...


@dataclass
class TurnAdmissionService:
    session: DiagnosisSession
    projector: DiagnosisContextProjector
    progress: ProgressAndStallTracker
    read_coordinator: DiagnosisReadCoordinator
    scoping: _ScopingAdmission
    model_calls_remaining: Callable[[], int | None]
    symptom_types: set[SymptomType]
    validate_conclusion: Callable[[DiagnosisResult], None] | None
    bind_delivered_route_input: Callable[
        [
            VerificationGoalProposal,
            tuple[str, ...],
            set[str],
            CaseRecord,
            InvestigationScope,
            InMemoryEvidenceLedger,
            ContextEpochs,
        ],
        VerificationGoalProposal,
    ]
    admission_state: dict[str, JsonValue] = dataclass_field(
        default_factory=lambda: {"consecutive_rejections": 0},
        init=False,
    )
    dispatched_handoffs: set[tuple[str, int, int | None]] = dataclass_field(default_factory=set, init=False)
    pool_feedback: dict[str, tuple[str, object, bool]] = dataclass_field(
        default_factory=dict, init=False,
    )
    pool_reasoning_progress: dict[str, set[tuple[object, ...]]] = dataclass_field(default_factory=dict, init=False)
    pending_pool_knowledge: set[tuple[object, ...]] = dataclass_field(default_factory=set, init=False)
    pending_pool_metadata: set[str] = dataclass_field(default_factory=set, init=False)
    reasoning_receipt: dict[str, JsonValue] = dataclass_field(default_factory=dict, init=False)
    processed_pool_batches: set[str] = dataclass_field(default_factory=set, init=False)

    def accept_question_dispositions(
        self,
        turn: DiagnosisTurn,
        context: ContextPack,
    ) -> tuple[list[dict[str, JsonValue]], list[str]]:
        session = self.session
        result = context.question_result
        result_ref = result.link.action_ref if result is not None else None
        result_received = result_ref in session.delivered_question_results
        active_ref = result.link.question_ref if result is not None and result_received else None
        selected = {row.ref: row for row in context.epistemic_state.critical_unknowns}
        declared = {row.ref for row in turn.critical_unknowns} - selected.keys()
        relevant_results = []
        dispositions: list[dict[str, JsonValue]] = []
        pending_dispositions: list[dict[str, JsonValue]] = []
        seen: set[str] = set()
        terminal = frozenset(
            row.finding.finding_id
            for row in context.finding_summary
            if row.finding.assertion_truth in {TruthValue.TRUE, TruthValue.FALSE}
        )
        for index, item in enumerate(turn.question_dispositions):
            ref = item.question_ref or active_ref
            if ref is None and len(declared) == 1 and item.outcome in {"OPEN", "ANSWERED"}:
                ref = next(iter(declared))
            if ref is None or (ref not in selected and ref not in declared) or ref in seen:
                raise ContractViolation(
                    f"INVALID_QUESTION_DISPOSITION_REF: {ref}; only use a committed GDA question "
                    f"ref from epistemic_state.critical_unknowns "
                    f"({', '.join(sorted(selected)) or 'none'}) "
                    "or declare the matching question in this turn"
                )
            seen.add(ref)
            related = session.pending_question_results.get(
                ref, result if ref == active_ref else None
            )
            if related is None and ref in selected:
                related = selected[ref].latest_investigation
            related_ref = related.link.action_ref if related is not None else None
            related_received = related_ref in session.delivered_question_results
            if item.outcome in {"NO_CHANGE", "NOT_APPLICABLE"} and not related_received:
                raise ContractViolation(
                    f"QUESTION_DISPOSITION_REQUIRES_DELIVERED_RESULT: {ref}; "
                    "only use 'NO_CHANGE' or 'NOT_APPLICABLE' for a delivered question_result, "
                    "otherwise omit unchanged questions or use 'OPEN'/'DROPPED'"
                )
            if (
                item.outcome == "ANSWERED"
                and related is not None
                and (
                    related.outcome == "REJECTED"
                    or related.status
                    in {
                        "ERROR",
                        "UNSUPPORTED",
                        "FAILED",
                        "TIMED_OUT",
                    }
                )
            ):
                detail_err = f", error={related.error_code}" if related.error_code else ""
                raise ContractViolation(
                    f"QUESTION_RESULT_CANNOT_SUPPORT_ANSWER: {ref}; "
                    f"latest result had outcome={related.outcome}, "
                    f"status={related.status}{detail_err}; "
                    "use outcome='OPEN', 'NO_CHANGE', 'NOT_APPLICABLE', "
                    "or 'DROPPED' instead of 'ANSWERED'"
                )
            direct = self.projector.direct_answer_basis(
                selected.get(ref), tuple(ref for ref in item.basis_refs if isinstance(ref, str)),
            )
            grounds: list[str] = [direct[0]] if direct else []
            non_answer_cognition = {
                *(hyp.ref for hyp in context.epistemic_state.hypotheses),
                *(hyp.ref for hyp in turn.hypotheses),
                *(row.ref for row in context.epistemic_state.interpretations),
                *(row.ref for row in turn.candidate_interpretations),
            } if item.outcome != "ANSWERED" else set()
            covered = direct[1] if direct else set()
            for offset, basis in enumerate(item.basis_refs):
                if isinstance(basis, EvidenceQuote):
                    if session.access is None:
                        raise ContractViolation("QUOTE_SOURCE_UNAVAILABLE")
                    span = session.access.quote_span(
                        basis, f"question_updates[{index}].basis_refs[{offset}]"
                    )
                    grounds.append(span.span_id)
                    continue
                if basis in covered:
                    continue
                if basis in non_answer_cognition:
                    grounds.append(basis)
                    continue
                if item.outcome != "ANSWERED" and basis.startswith("assess:"):
                    material = self.projector.shared_claim_material(context)
                    self.check_hypothesis_basis(
                        basis, "question_updates.basis_refs", material, neutral=True,
                    )
                    grounds.append(basis)
                    continue
                if basis.startswith("obs:"):
                    ev_candidates = [
                        row.evidence_id
                        for row in session.current_general_evidence().values()
                        if row.observation_id == basis and row.fact.get("kind") != "raw_cli"
                        and row.evidence_id in session.delivered_question_basis
                        and self.projector.question_basis_is_current(row.evidence_id, terminal)
                    ]
                    span_candidates = (
                        [
                            span.span_id
                            for span in session.access.spans()
                            if span.observation_id == basis
                            and span.span_id in session.delivered_question_basis
                            and self.projector.question_basis_is_current(
                                span.span_id, terminal, verify_span=True
                            )
                        ]
                        if session.access is not None
                        else []
                    )
                    candidates = list(dict.fromkeys((*ev_candidates, *span_candidates)))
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
                        row.observation_id == basis for row in session.committed_observations
                    ) or any(row.observation_id == basis for row in context.observation_summary)
                    detail = (
                        "observation is archived/stale/unauthorized "
                        "or has no delivered evidence/window"
                        if known_obs
                        else "unknown observation_id"
                    )
                    raise ContractViolation(
                        f"INVALID_QUESTION_ANSWER_BASIS: {basis} ({detail}). Cite an active "
                        "delivered Evidence ID, exact stdout quote or retained span, "
                        "or current Finding ID."
                    )
                if basis.startswith("receipt:") or (
                    basis.startswith("ev:") and (raw := session.ledger.get(basis))
                    and raw.fact.get("kind") == "raw_cli"
                ):
                    raise ContractViolation("RAW_BASIS_REQUIRES_QUOTE")
                if (
                    result is not None
                    and result_received
                    and session.question_report is not None
                    and basis in result.assessment_refs
                    and (
                        completed := session.completed_assessments.get(
                            session.question_report.goal_id
                        )
                    )
                    is not None
                    and (assessment := completed[0].assessment_projection(completed[1])) is not None
                    and assessment.status in {"SUPPORTED", "REFUTED"}
                    and basis in assessment.basis_assessment_refs
                ):
                    admitted = next(
                        (
                            row.proposal
                            for row in session.question_report.accepted_assessments
                            if row.assessment_id == basis
                        ),
                        None,
                    )
                    if admitted is not None:
                        sources = (
                            *admitted.evidence_refs,
                            *admitted.finding_refs,
                            *admitted.span_refs,
                        )
                        if sources and all(
                            source in session.delivered_question_basis
                            and self.projector.question_basis_is_current(
                                source, terminal, verify_span=True
                            )
                            for source in sources
                        ):
                            grounds.extend(sources)
                            continue
                if (
                    basis.startswith("assess:")
                    or basis not in session.delivered_question_basis
                    or not self.projector.question_basis_is_current(
                        basis, terminal, verify_span=True
                    )
                ):
                    valid_examples = [
                        *[
                            row.evidence_id
                            for row in context.evidence_summary
                            if row.evidence_id in session.delivered_question_basis
                            and self.projector.question_basis_is_current(row.evidence_id, terminal)
                        ][:4],
                        *sorted(terminal)[:2],
                    ]
                    hint = (
                        f" Valid delivered refs: {', '.join(valid_examples)}."
                        if valid_examples
                        else ""
                    )
                    raise ContractViolation(
                        f"INVALID_QUESTION_ANSWER_BASIS: {basis}. Cite the active Evidence ID "
                        "from the delivered fact, an exact quote or retained span of a substantive "
                        "raw window, "
                        "or the direct report basis_ref for this question. A failed or "
                        "unsupported read supplies a limitation. Keep the question OPEN "
                        f"when the fact is still missing.{hint}"
                    )
                grounds.append(basis)
            data = item.model_dump(mode="json", exclude_none=True)
            data.update(question_ref=ref, basis_refs=list(dict.fromkeys(grounds)))
            if grounds != list(item.basis_refs) and all(
                isinstance(ref, str) for ref in item.basis_refs
            ):
                data["cited_refs"] = list(item.basis_refs)
            if ref in declared:
                pending_dispositions.append(data)
            else:
                dispositions.append(data)
            if related_received and related_ref is not None:
                relevant_results.append(related_ref)
        return [*dispositions, *pending_dispositions], relevant_results

    def _validate_interpretation_delta(
        self, turn: DiagnosisTurn | DiagnosisProposal, context: ContextPack, revision: int,
    ) -> frozenset[str]:
        state = deepcopy(self.session.epistemic)
        declared = {row.ref for row in turn.candidate_interpretations}
        allowed = declared | {row.ref for row in context.epistemic_state.interpretations}
        replacements: set[str] = set()
        for index, row in enumerate(turn.candidate_interpretations):
            if row.supersedes_ref:
                if (
                    row.ref in self.session.epistemic.interpretation_refs
                    or row.supersedes_ref in replacements
                    or row.supersedes_ref not in allowed | self.session.epistemic.interpretation_refs
                    or row.supersedes_ref == row.ref
                ):
                    raise ReferenceIssue(
                        "INTERPRETATION_SUPERSEDES", "WRONG_TYPE",
                        f"interpretations[{index}].supersedes_ref", row.supersedes_ref,
                    )
                replacements.add(row.supersedes_ref)
        # If a row both declares and retires a predecessor in the same delta, a
        # cycle would retire the entire chain without leaving a current successor.
        successors = {row.ref: row.supersedes_ref for row in turn.candidate_interpretations if row.supersedes_ref}
        for ref in successors:
            path = {ref}
            parent = successors[ref]
            while parent in successors:
                if parent in path:
                    raise ContractViolation("CYCLIC_INTERPRETATION_SUPERSEDES: interpretations.supersedes_ref")
                path.add(parent)
                parent = successors[parent]
        state.record_turn({"candidate_interpretations": [
            row.model_dump() for row in turn.candidate_interpretations
        ]}, revision=revision)
        current = frozenset(
            row["ref"] for row in state.interpretations() if row["ref"] in allowed
            and state.interpretation_is_current(row["ref"], row["revision"], self.projector.interpretation_source_is_current)
        )
        for index, row in enumerate(turn.candidate_interpretations):
            for ref in row.depends_on_interpretations:
                if ref not in current:
                    raise ReferenceIssue(
                        "INTERPRETATION_BASIS", "STALE", f"interpretations[{index}].basis_refs", ref,
                    )
        return current

    def _require_response_snapshot(
        self, tx: DomainTransaction | None = None, *, check_evidence: bool = True,
    ) -> None:
        session = self.session
        if tx is None:
            session.require_current_model_context()
            ledger = session.ledger.active_for_case(session.case.case_id)
        else:
            if tx.get(session.case.case_id) != session.case:
                raise ContractViolation("MODEL_CASE_CONTEXT_CHANGED")
            session.require_current_read_context(tx, ())
            ledger = tx.evidence(session.case.case_id)
        current = session.case.revision, session.scope.revision, evidence_version(session.epochs, ledger)
        snapshot = self.projector.model_snapshot
        if snapshot is None or snapshot[:2] != current[:2]:
            raise ContractViolation("REASONING_CONTEXT_CHANGED")
        if check_evidence and snapshot[2] != current[2]:
            raise ContractViolation("REASONING_CONTEXT_CHANGED")

    def _reasoning_rejection(
        self, exc: ContractViolation, revision: int, tool_call: tuple[str, str], *,
        extra: dict | None = None,
    ) -> dict:
        reason = str(exc)
        if reason == "MODEL_CASE_CONTEXT_CHANGED":
            self.session.decision_conflict = True
        issue = {
            "stage": "HOST_ADMISSION", "code": reason.partition(":")[0], "reason": reason,
            **(exc.feedback() if isinstance(exc, ReferenceIssue) else {}),
            **(extra or {}),
        }
        self.session.trace.append("diagnosis_turn_rejected", {
            "diagnosis_revision": revision, "invocation": tool_call[0], "tool_call_id": tool_call[1],
            "reason": reason, "admission_issue": issue,
        })
        return issue

    def review_reasoning(
        self, delta: SubmitReasoningUpdate | CognitionUpdate, revision: int, required_stop: str | None,
        tool_call: tuple[str, str], *, defer_progress: bool,
    ) -> tuple[dict[str, str], JsonValue | None]:
        session = self.session
        self.reasoning_receipt = {}
        if isinstance(delta, GRAPH_UPDATE_TYPES):
            try:
                if required_stop is not None:
                    raise ContractViolation(required_stop)
                session.refresh_projection_evidence()
                self._require_response_snapshot(check_evidence=False)
                changed, refs = commit_cognition(
                    session, delta, producer=Producer(role="diagnosis.general"),
                    tool_call=tool_call, revision=revision,
                    resolve_material=partial(self.projector.cognition_material, delivered=True),
                    current_material=self.projector.cognition_material,
                    resolve_report=self.projector.hypothesis_report,
                    delivered_claims=session.delivered_cognition_claims,
                    validate_transaction=self._require_response_snapshot,
                )
            except (ContractViolation, PermissionDenied, ValidationError) as exc:
                return {}, self._reasoning_rejection(
                    exc if isinstance(exc, ContractViolation) else ContractViolation(str(exc)),
                    revision, tool_call, extra={"committed": False},
                )
            if changed:
                self.progress.record_progress(
                    outcome="SUBMIT_REASONING_UPDATE",
                    committed_knowledge={("cognition", delta.model_dump_json(exclude_unset=True))},
                )
            return refs, None
        for event in reversed(session.trace.events):
            payload = event["payload"]
            if (
                event["kind"] == "diagnosis_turn"
                and (payload.get("invocation"), payload.get("tool_call_id")) == tool_call
                and "local_refs" in payload
            ):
                receipt = payload.get("reasoning_receipt")
                if isinstance(receipt, dict):
                    self.reasoning_receipt = dict(receipt)
                return dict(payload["local_refs"]), None

        session.refresh_projection_evidence()
        try:
            self._require_response_snapshot(check_evidence=False)
            context = self.projector.model_context
            assert context is not None
            state = self.projector.current_epistemic()
            def observation_basis(ref: str, field: str) -> str:
                self.check_hypothesis_basis(ref, field, {})
                if not (
                    ref.startswith("span:") or session.ledger.get(ref) is not None
                ) or not self.projector.interpretation_source_is_current(ref):
                    raise ReferenceIssue("INTERPRETATION_BASIS", "NOT_FOUND", field, ref)
                return ref

            proposal, local_refs = bind_reasoning_update(
                delta, case_id=session.case.case_id, tool_call=tool_call,
                known={
                    "hyp": {row.ref for row in state.hypotheses},
                    "question": {row.ref for row in state.critical_unknowns},
                    "interp": set(session.epistemic.interpretation_refs),
                },
                observation_basis=observation_basis,
            )
            necessary = {ref for row in state.hypotheses for ref in row.necessary_unknown_refs}
            necessary.update(ref for row in proposal.hypotheses for ref in row.necessary_question_refs)
            answered = {row.ref for row in state.critical_unknowns if row.disposition == "ANSWERED"}
            for row in proposal.critical_unknowns:
                if row.supersedes_ref in necessary - answered:
                    raise ContractViolation(
                        f"NECESSARY_QUESTION_REQUIRES_ANSWER: {row.supersedes_ref}"
                    )
        except (ContractViolation, ValidationError) as exc:
            issue = exc if isinstance(exc, ContractViolation) else ContractViolation("INVALID_REASONING_UPDATE")
            return {}, self._reasoning_rejection(issue, revision, tool_call)
        issue = self.review_turn(
            proposal, revision, required_stop, tool_call=tool_call,
            local_refs=local_refs, defer_progress=defer_progress,
        )
        if issue is not None:
            return {}, issue
        # The Case revision can advance here, while scope, evidence and original delivery stay fixed.
        assert self.projector.model_snapshot is not None
        self.projector.model_snapshot = session.case.revision, *self.projector.model_snapshot[1:]
        return local_refs, None

    def review_native_decision(
        self, action: ConcludeAction | AbstainAction, revision: int, required_stop: str | None,
        tool_call: tuple[str, str], local_refs: Mapping[str, str],
    ) -> JsonValue | None:
        try:
            self.session.refresh_projection_evidence()
            self._require_response_snapshot()
            action = bind_decision_refs(action, local_refs)
            if isinstance(action, AbstainAction):
                known = {row.ref for row in self.projector.current_epistemic().critical_unknowns
                         if row.disposition == "OPEN"}
                if unknown := set(action.blocking_unknown_refs) - known:
                    ref = next(ref for ref in action.blocking_unknown_refs if ref in unknown)
                    index = action.blocking_unknown_refs.index(ref)
                    issue = self._reasoning_rejection(
                        ReferenceIssue(
                            "BLOCKING_PRECONDITION", "NOT_FOUND",
                            f"blocking_unknown_refs[{index}]", ref,
                        ), revision, tool_call, extra={
                            "code": "UNKNOWN_BLOCKING_PRECONDITION",
                            "available_question_refs": sorted(known)[:8],
                            "next_step": (
                                "Use the open question ref from the Context Pack or omit blockers."
                            ),
                        },
                    )
                    return issue
        except ContractViolation as exc:
            return self._reasoning_rejection(exc, revision, tool_call)
        return self.review_turn(action, revision, required_stop, tool_call=tool_call)

    def review_native_action(
        self, action: DiagnosisAction, revision: int, required_stop: str | None,
        tool_call: tuple[str, str],
    ) -> JsonValue | None:
        if isinstance(action, (
            ReadNetworkDiagnosisAction, ReadCliDiagnosisAction, InspectEvidenceDiagnosisAction,
            LoadSkillDiagnosisAction, ReviseScopeAction,
        )):
            self.session.refresh_projection_evidence()
            try:
                self._require_response_snapshot()
            except ContractViolation as exc:
                return self._reasoning_rejection(exc, revision, tool_call)
        return self.review_turn(action, revision, required_stop, tool_call=tool_call)

    def review_turn(
        self, incoming: DiagnosisAction | DiagnosisProposal, revision: int, required_stop: str | None,
        *, tool_call: tuple[str, str] | None = None,
        local_refs: Mapping[str, str] | None = None, defer_progress: bool = False,
    ) -> JsonValue | None:
        try:
            return self._review_turn(
                incoming, revision, required_stop, tool_call=tool_call,
                local_refs=local_refs, defer_progress=defer_progress,
            )
        finally:
            if self.session.access:
                self.session.access.discard_assessment_windows()

    def _review_turn(
        self,
        incoming: DiagnosisAction | DiagnosisProposal,
        revision: int,
        required_stop: str | None,
        *,
        tool_call: tuple[str, str] | None = None,
        local_refs: Mapping[str, str] | None = None,
        defer_progress: bool = False,
    ) -> JsonValue | None:
        if isinstance(incoming, DiagnosisProposal):
            turn = incoming
        else:
            turn = DiagnosisTurn(
                action=incoming,
                critical_unknowns=getattr(incoming, "critical_unknowns", ()),
                candidate_interpretations=getattr(incoming, "candidate_interpretations", ()),
                question_dispositions=getattr(incoming, "question_dispositions", ()),
            )
        session = self.session
        session.refresh_projection_evidence()
        session.refresh_obligations()
        current_version = evidence_version(
            session.epochs, session.ledger.active_for_case(session.case.case_id),
        )
        if isinstance(
            turn.action,
            (ConcludeAction, VerifyOpenAction, VerifyFormalAction, DelegateScopingAction),
        ):
            if self.projector.model_snapshot is None:
                raise RuntimeError("Missing model input snapshot")
            authoritative_revision = session.case.revision
            if session.store is not None:
                with session.store.transaction(write=False) as tx:
                    authoritative_revision = tx.get(session.case.case_id).revision
            for field, proposed, actual in (
                ("CASE_REVISION", self.projector.model_snapshot[0], authoritative_revision),
                ("SCOPE_REVISION", self.projector.model_snapshot[1], session.scope.revision),
                ("EVIDENCE_VERSION", self.projector.model_snapshot[2], current_version),
            ):
                if proposed != actual:
                    if field == "CASE_REVISION":
                        session.decision_conflict = True
                    reason = f"DECISION_{field}_MISMATCH"
                    session.trace.append(
                        "diagnosis_turn_rejected",
                        {
                            "diagnosis_revision": revision,
                            "next_action": turn.next_action.value,
                            "reason": reason,
                        },
                    )
                    return {"stage": "HOST_ADMISSION", "code": reason, "reason": reason}
        context = self.projector.model_context
        if context is None or self.projector.model_snapshot != (
            session.case.revision, session.scope.revision, current_version,
        ):
            context = self.projector.pack()
        else:
            current_ids = {finding.finding_id for _, finding in session.current_pairs()}
            context = context.model_copy(update={
                "epistemic_state": self.projector.current_epistemic(),
                "finding_summary": tuple(
                    row for row in context.finding_summary if row.finding.finding_id in current_ids
                ),
            })
        try:
            pending_dispositions, disposition_result_refs = self.accept_question_dispositions(
                turn,
                context,
            )
        except (ContractViolation, PermissionDenied, BudgetExceeded, UnsupportedCapability) as exc:
            reason = str(exc)
            feedback = {
                "stage": "HOST_ADMISSION",
                "code": reason.partition(":")[0],
                "field_path": reason.partition(": ")[2]
                if reason.startswith("QUOTE_")
                else "question_dispositions",
                "reason": reason,
            }
            session.trace.append(
                "diagnosis_turn_rejected",
                {
                    "diagnosis_revision": revision,
                    "next_action": turn.next_action.value,
                    "reason": reason,
                    "admission_issue": feedback,
                    **({"invocation": tool_call[0], "tool_call_id": tool_call[1]} if tool_call else {}),
                },
            )
            return feedback
        disposition_spans = {ref for item in pending_dispositions for ref in item["basis_refs"]
                             if isinstance(ref, str) and ref.startswith("span:")}
        turn = turn.model_copy(update={"question_dispositions": ()})
        delivered_evidence = session.current_general_evidence()
        if self.projector.model_context is not None:
            turn = _bind_interpretation_evidence_refs(
                turn, context, self.projector.model_context, session.access,
                delivered_evidence=delivered_evidence,
            )
        previous_snapshots = {
            item.ref: item
            for item in (
                track.current for track in session.epistemic._hypotheses.values() if track.history
            )
        }
        try:
            claim_material = self.projector.shared_claim_material(context)
            report_evidence = self.projector.current_claim_evidence(claim_material)
            interpretation_refs = neutral_claim_refs = frozenset()
            if local_refs is not None:
                interpretation_refs = self._validate_interpretation_delta(turn, context, revision)
                records, _ = self.projector.assessment_records(session.completed_assessments.values())
                neutral_claim_refs = frozenset(records.keys() & session.delivered_claims)
                current = self.projector.structural_projection().citation_basis()
                neutral_claim_refs |= frozenset(
                    ref for ref, basis in session.delivered_structure.items()
                    if current.get(ref) == basis
                )
            turn = _bind_hypothesis_updates(
                turn,
                previous_snapshots,
                context,
                session.delivered_question_basis,
                hypothesis_updates=getattr(incoming, "hypotheses", ()),
                claim_material=claim_material,
                delivered_claims=session.delivered_claims,
                check_basis=lambda ref, field, neutral: self.check_hypothesis_basis(
                    ref, field, claim_material, neutral=neutral,
                ),
                neutral_claim_refs=neutral_claim_refs,
                interpretation_refs=interpretation_refs,
                delivered_evidence=delivered_evidence,
                report_evidence=report_evidence,
                delivered_spans={
                    ref for ref in session.delivered_question_basis if ref.startswith("span:")
                    and session.access is not None and session.access.assessment_span_source(ref) is not None
                },
            )
            if isinstance(turn.action, (VerifyOpenAction, VerifyFormalAction)):
                action = turn.action
                assert self.projector.model_context is not None
                proposal_context = self.projector.model_context
                known = {row.ref for row in proposal_context.epistemic_state.hypotheses} | {
                    row.ref for row in turn.hypotheses
                }
                spec = action.goal
                full = isinstance(spec, FullMechanism)
                refs = (spec.hypothesis,) if full else spec.related_hypotheses
                states = {row.ref: row for row in proposal_context.epistemic_state.hypotheses}
                for index, ref in enumerate(refs):
                    goal_error_path = (
                        "goal.hypothesis" if full else f"goal.related_hypotheses[{index}]"
                    )
                    if ref not in known:
                        raise ContractViolation("UNKNOWN_VERIFICATION_HYPOTHESIS")
                    if ref in states and (
                        states[ref].investigation_priority == "STOPPED"
                        or states[ref].assessment == "RETIRED"
                    ):
                        raise ContractViolation("HYPOTHESIS_INVESTIGATION_STOPPED")
                if full and tool_call and spec.hypothesis not in states:
                    raise ContractViolation("FULL_MECHANISM_SUBJECT_REQUIRED")
                unknowns = {
                    row.ref
                    for row in proposal_context.epistemic_state.critical_unknowns
                    if row.disposition == "OPEN"
                } | {row.ref for row in turn.critical_unknowns}
                if action.question_ref is not None and action.question_ref not in unknowns:
                    raise ContractViolation(f"UNKNOWN_VERIFICATION_QUESTION: {action.question_ref}")
                if action.question_ref is not None and action.question_ref not in {
                    row.ref for row in context.epistemic_state.critical_unknowns
                    if row.disposition == "OPEN"
                } | {row.ref for row in turn.critical_unknowns}:
                    raise ContractViolation("STALE_VERIFICATION_QUESTION")
                evidence = tuple(
                    row.evidence_id
                    for row in proposal_context.evidence_summary
                    if row.active and row.epoch_match is EpochMatch.MATCH
                )
                selected_evidence = evidence
                if isinstance(action, VerifyOpenAction) and action.evidence_refs is not None:
                    for index, ref in enumerate(action.evidence_refs):
                        if ref not in evidence:
                            session.resolve_general_evidence(
                                ref, f"evidence_refs[{index}]", strict_epochs=True,
                            )
                    selected_evidence = tuple(dict.fromkeys(action.evidence_refs))
                if full:
                    selected = states.get(spec.hypothesis)
                    if selected and any(
                        not session.case.task.allows_fault_target(device)
                        for device in selected.fault_targets
                    ):
                        raise ContractViolation("VERIFICATION_FAULT_TARGET_EXCLUDED")
                    focus = spec.investigation_focus or (
                        selected.mechanism
                        if selected
                        else next(
                            row.mechanism for row in turn.hypotheses if row.ref == spec.hypothesis
                        )
                    )
                else:
                    focus = spec.question
                question_ref = action.question_ref
                if question_ref is None and action.parent_goal_ref:
                    parent = session.completed_reports.get(action.parent_goal_ref)
                    parent_questions = {
                        ref
                        for checkpoint in session.epistemic_commits
                        if parent
                        and parent.agent_reported
                        and checkpoint.epochs == session.epochs
                        and checkpoint.task == session.case.task
                        and checkpoint.context.scope_revision == session.scope.revision
                        and checkpoint.assignment.goal.goal_id == parent.goal_id
                        for ref in checkpoint.assignment.goal.critical_unknown_refs
                        if ref in unknowns
                    }
                    if len(parent_questions) == 1:
                        question_ref = next(iter(parent_questions))
                request = VerificationGoalProposal(
                    question=focus,
                    purpose="CONFIRM_MECHANISM" if full else spec.purpose,
                    **(
                        {"expected_decision_impact": action.expected_decision_impact,
                         "cli_reads": action.cli_reads, "object_refs": action.object_refs}
                        if isinstance(action, VerifyOpenAction)
                        else {}
                    ),
                    hypothesis_refs=refs,
                    assessment_scope=action.conclusion_scope,
                    causal_scope="ACTUAL_FAULT_CONTRIBUTION" if full else spec.causal_scope,
                    verification_scope="FULL_MECHANISM" if full else "PREMISE_ONLY",
                    parent_goal_ref=action.parent_goal_ref,
                    critical_unknown_refs=(question_ref,) if question_ref else (),
                    evidence_refs=selected_evidence,
                    evidence_handoff_requested=isinstance(action, VerifyOpenAction)
                    and action.evidence_refs is not None,
                    span_refs=tuple(row.span_id for row in proposal_context.retained_spans[:8]),
                    requested_operation=(
                        action.requested_operation
                        if isinstance(action, VerifyFormalAction)
                        else None
                    ),
                    targets=action.targets,
                )
                request = self.bind_delivered_route_input(
                    request,
                    selected_evidence,
                    session.delivered_question_basis,
                    session.case,
                    session.scope,
                    session.ledger,
                    session.epochs,
                )
                turn = turn.model_copy(update={"verification_goal": request})
            if isinstance(turn.action, ConcludeAction):
                assert self.projector.model_snapshot is not None
                turn = turn.model_copy(
                    update={
                        "decision_proposal": turn.action.to_decision_proposal(
                            case_revision=self.projector.model_snapshot[0],
                            scope_revision=self.projector.model_snapshot[1],
                            evidence_version=self.projector.model_snapshot[2],
                        )
                    }
                )
        except (ContractViolation, ValidationError) as exc:
            reason = (
                str(exc)
                if isinstance(exc, ContractViolation)
                else (
                    f"INVALID_VERIFICATION_REQUEST: {exc.errors(include_input=False)[0]['msg']}"
                    if isinstance(turn.action, (VerifyOpenAction, VerifyFormalAction))
                    else "INVALID_HYPOTHESIS_UPDATE: use compatible fields and evidence references"
                )
            )
            feedback = {
                "stage": "HOST_ADMISSION",
                "code": reason.partition(":")[0],
                "field_path": {
                    "UNKNOWN_VERIFICATION_QUESTION": "question_ref",
                    "STALE_VERIFICATION_QUESTION": "question_ref",
                    "UNKNOWN_VERIFICATION_EVIDENCE": "evidence_refs",
                }.get(reason.partition(":")[0], "hypotheses"),
                "reason": reason,
                "committed": False,
                "committed_hypothesis_refs": _sorted_json_list(previous_snapshots),
                **(exc.feedback if isinstance(exc, _HypothesisUpdateViolation) else {}),
                **(exc.feedback() if isinstance(exc, ReferenceIssue) else {}),
            }
            if isinstance(turn.action, (VerifyOpenAction, VerifyFormalAction)):
                if isinstance(exc, ValidationError):
                    issue = exc.errors(include_input=False)[0]
                    field = (issue.get("ctx") or {}).get("field") or next(
                        iter(issue["loc"]), "goal"
                    )
                    feedback["field_path"] = {
                        "hypothesis_refs": "goal.related_hypotheses", "purpose": "goal.purpose",
                        "assessment_scope": "conclusion_scope",
                    }.get(field, field)
                elif feedback["code"] in {
                    "HYPOTHESIS_INVESTIGATION_STOPPED", "FULL_MECHANISM_SUBJECT_REQUIRED",
                    "UNKNOWN_VERIFICATION_HYPOTHESIS", "VERIFICATION_FAULT_TARGET_EXCLUDED",
                }:
                    feedback["field_path"] = goal_error_path
            if feedback["code"] in {"UNKNOWN_VERIFICATION_QUESTION", "STALE_VERIFICATION_QUESTION"}:
                feedback["available_question_refs"] = list[JsonValue](sorted(
                    row.ref for row in context.epistemic_state.critical_unknowns
                    if row.disposition == "OPEN"
                )[:8])
                feedback["next_step"] = (
                    "Choose a related open question or omit question_ref."
                )
            session.trace.append(
                "diagnosis_turn_rejected",
                {
                    "diagnosis_revision": revision,
                    "next_action": turn.next_action.value,
                    "reason": reason,
                    "admission_issue": feedback,
                    **({"invocation": tool_call[0], "tool_call_id": tool_call[1]} if tool_call else {}),
                },
            )
            return feedback
        verdict = _review_turn(
            turn,
            context=context,
            task=session.case.task,
            known_hypotheses=session.known_hypotheses,
            required_stop=required_stop,
            delivered_evidence=delivered_evidence,
            report_evidence=report_evidence,
        )
        if verdict is None:
            verdict = _span_reference_verdict(
                turn, context, session.access, self.projector.model_context,
                delivered_evidence=delivered_evidence,
            )
        if verdict is None:
            k_refs = {ref for item in turn.hypotheses for ref in item.knowledge_refs}
            k_refs.update(
                ref for item in turn.candidate_interpretations for ref in item.knowledge_refs
            )
            if any(session.skill_state.resolve_knowledge_ref(ref) is None for ref in k_refs):
                reason = "INVALID_KNOWLEDGE_REFERENCE"
                verdict = _AdmissionVerdict(reason=reason, feedback=reason)
        if verdict is None and turn.candidate_interpretations:
            declared_hyps = session.known_hypotheses | {item.ref for item in turn.hypotheses}
            declared_interps = set(session.epistemic.interpretation_refs) | {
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
            if verdict is None and local_refs is None:
                # Legacy structured proposals are not pre-bound by the native delta preview.
                deps_map: dict[str, tuple[str, ...]] = {
                    row["ref"]: tuple(row["depends_on_interpretations"])
                    for row in session.epistemic.interpretations()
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
            activity = self.read_coordinator.read_identity(action.request)
        elif isinstance(action, InspectEvidenceDiagnosisAction) and isinstance(
            action.request.root,
            SearchEvidenceAction,
        ):
            activity = action.request.root.model_dump(mode="json", exclude_none=True)
        if (
            verdict is None
            and isinstance(action, InspectEvidenceDiagnosisAction)
            and session.access is None
        ):
            reason = "EVIDENCE_ACCESS_UNAVAILABLE"
            verdict = _AdmissionVerdict(reason=reason, feedback=reason)
        if verdict is None:
            turn = turn.model_copy(
                update={
                    field: tuple(
                        item.model_copy(
                            update={
                                "knowledge_refs": tuple(
                                    session.skill_state.resolve_knowledge_ref(ref) or ref
                                    for ref in item.knowledge_refs
                                ),
                            }
                        )
                        for item in getattr(turn, field)
                    )
                    for field in ("hypotheses", "candidate_interpretations")
                }
            )
        payload = turn.model_dump(
            mode="json",
            exclude={"action"} if isinstance(action, InspectEvidenceDiagnosisAction) else set(),
        )
        previous_pins = topology_citation_pins(session.trace.events)
        structure_basis = {}
        for hypothesis in turn.hypotheses:
            prior = previous_pins.get(hypothesis.ref, {})
            pins = {
                ref: prior.get(ref, session.delivered_structure.get(ref))
                for ref in hypothesis.basis_refs
                if ref in prior or ref in session.delivered_structure
            }
            if pins or prior:
                structure_basis[hypothesis.ref] = pins
        if structure_basis:
            payload["structure_basis"] = structure_basis
        if isinstance(action, InspectEvidenceDiagnosisAction):
            payload["action"] = {"kind": action.kind, "operation": action.request.operation}
        payload.update(
            diagnosis_revision=revision,
            scope_revision=context.investigation_scope.revision,
        )
        payload.update(decision=turn.decision.value, next_action=turn.next_action.value)
        if tool_call is not None:
            payload.update(invocation=tool_call[0], tool_call_id=tool_call[1])
        if local_refs is not None:
            payload["local_refs"] = dict(local_refs)
        if turn.verification_goal is not None:
            payload["verification_goal_id"] = f"goal:{session.case.case_id}:{revision}:1"
        proposal = turn.decision_proposal
        projected = deepcopy(session.epistemic)
        candidate_result = None
        admitted_read = None
        link = None
        open_path_questions: list[dict[str, JsonValue]] = []
        if verdict is None:
            try:
                if (
                    activity is not None
                    and self.progress.stall_key(activity) in self.progress.stalled_actions
                ):
                    raise ContractViolation("INVESTIGATION_ACTION_ALREADY_STALLED")
                if activity is not None and self.progress.stall_alternatives():
                    targets = self.progress.activity_devices(activity)
                    if targets and set(targets) <= set(self.progress.stalled_devices):
                        raise ContractViolation("INVESTIGATION_SWITCH_DEVICE_REQUIRED")
                projected.record_turn(turn, revision=revision)
                if pending_dispositions:
                    projected.record_question_dispositions(pending_dispositions, revision)
                    payload["question_dispositions"] = pending_dispositions
                state = projected.summary()
                if local_refs is not None:
                    self._require_response_snapshot()
                if tool_call is not None and turn.decision is DiagnosisDecision.CONCLUDE:
                    state = self.projector.current_epistemic()
                no_change = (
                    local_refs is not None and projected.summary() == session.epistemic.summary()
                    and projected.interpretation_history == session.epistemic.interpretation_history
                    and not disposition_result_refs
                )
                if local_refs is not None:
                    self.reasoning_receipt = {"changed": not no_change}
                    before_gate = session.gda_read_gate_blocked(context.epistemic_state.hypotheses)
                    if before_gate != session.gda_read_gate_blocked(state.hypotheses):
                        availability = self.projector.action_availability(
                            context.model_copy(update={"epistemic_state": state}),
                        )
                        self.reasoning_receipt["capability_change"] = availability
                    payload["reasoning_receipt"] = self.reasoning_receipt
                if isinstance(
                    action, (VerifyOpenAction, VerifyFormalAction, DelegateScopingAction)
                ):
                    linked_ref = (next(iter(turn.verification_goal.critical_unknown_refs), None)
                                  if turn.verification_goal else action.question_ref)
                    if linked_ref is not None:
                        link = projected.link_question(
                            linked_ref, revision, turn.next_action.value
                        )
                        payload["question_action"] = link.model_dump(mode="json")
                for hyp in turn.hypotheses:
                    associated = {
                        row.ref for row in state.critical_unknowns if hyp.ref in row.hypothesis_refs
                    }
                    if not set(hyp.necessary_unknown_refs) <= associated:
                        raise ContractViolation(f"INVALID_NECESSARY_UNKNOWN_REFERENCE: {hyp.ref}")
                if isinstance(
                    action, (ReadNetworkDiagnosisAction, ReadCliDiagnosisAction)
                ) and session.gda_read_gate_blocked(state.hypotheses):
                    raise ContractViolation("GDA_READS_AWAIT_FIRST_HANDOFF")
                if isinstance(action, ReadNetworkDiagnosisAction):
                    admitted_read = self.read_coordinator.prepare_read(
                        action.request,
                        context,
                        set(projected.hypothesis_refs),
                        session.read_seconds(),
                    )
                if isinstance(action, ReadCliDiagnosisAction):
                    admitted_read = self.read_coordinator.prepare_cli_read(
                        action.request,
                        set(projected.hypothesis_refs),
                        session.read_seconds(),
                    )
                if isinstance(action, DelegateScopingAction):
                    goal = ScopingGoal(
                        **action.goal.model_dump(exclude={"expected_result"}),
                        expected_result=action.goal.expected_result or action.goal.objective,
                        hypothesis_refs=tuple(sorted(projected.hypothesis_refs))[:4],
                    )
                    goal = goal.model_copy(update={"path_goal": derive_path_goal(goal)})
                    scoped_refs = self.projector.structural_projection().citation_basis()
                    visible_observations = {
                        row.observation_id
                        for row in session.committed_observations
                        if session.permits_relation_source(row)
                    }
                    validate_scoping_goal(
                        goal,
                        session.case.task,
                        projected.hypothesis_refs,
                        visible_observations,
                        set(scoped_refs),
                        {
                            ref
                            for ref in goal.evidence_refs
                            if (record := session.ledger.get(ref)) is not None
                            and record.case_id == session.case.case_id
                            and record.observation_id in visible_observations
                        },
                        session.access,
                    )
                    if session.read_seconds() <= 0:
                        raise ContractViolation("SCOPING_DEADLINE")
                    remaining = self.model_calls_remaining()
                    if remaining is not None and remaining < 2:
                        raise ContractViolation("SCOPING_REQUIRES_DIAGNOSIS_FOLLOW_UP")
                    previous_snapshot = self.scoping.previous_delegations.get(
                        scoping_goal_key(goal)
                    )
                    if (
                        previous_snapshot is not None
                        and previous_snapshot == self.scoping.scoping_snapshot(goal.path_goal)
                    ):
                        raise ContractViolation("SCOPING_GOAL_ALREADY_INVESTIGATED")
                    payload["scoping_delegation_id"] = (
                        f"scoping:{session.case.case_id}:{session.case.revision + 1}"
                    )
                    payload["parent_action_id"] = f"diagnosis:{revision}"
                if proposal is not None:
                    current_input = self.projector.decision_input(context)
                    if proposal.case_revision != session.case.revision:
                        raise ContractViolation("DECISION_CASE_REVISION_MISMATCH")
                    if proposal.scope_revision != session.scope.revision:
                        raise ContractViolation("DECISION_SCOPE_REVISION_MISMATCH")
                    if proposal.evidence_version != current_input.evidence_version:
                        raise ContractViolation("DECISION_EVIDENCE_VERSION_MISMATCH")
                    if not set(proposal.selected_hypotheses) <= {
                        row.ref for row in state.hypotheses
                    }:
                        raise ContractViolation("UNKNOWN_SELECTED_HYPOTHESIS")
                    if not set(proposal.blocking_unknown_refs) <= {
                        row.ref for row in state.critical_unknowns if row.disposition == "OPEN"
                    }:
                        raise ContractViolation("UNKNOWN_BLOCKING_PRECONDITION")
                if turn.decision is DiagnosisDecision.CONCLUDE:
                    assert proposal is not None
                    selected = set(proposal.selected_hypotheses)
                    necessary = {
                        ref
                        for hypothesis in state.hypotheses
                        if hypothesis.ref in selected
                        for ref in hypothesis.necessary_unknown_refs
                    }
                    if necessary - {
                        row.ref for row in state.critical_unknowns if row.disposition == "ANSWERED"
                    }:
                        raise ContractViolation("C1_NECESSARY_UNKNOWN_OPEN")
                    if SymptomType.REACHABILITY_FAILURE in self.symptom_types:
                        other_devices = set(context.inventory_devices) - {
                            anchor.device.upper() for anchor in proposal.anchors
                        }
                        open_path_questions = [
                            {
                                "ref": row.ref,
                                "question": row.question,
                                "target_objects": list[JsonValue](row.target_objects),
                            }
                            for row in state.critical_unknowns
                            if row.disposition == "OPEN"
                            and selected.intersection(row.hypothesis_refs)
                            and other_devices.intersection(
                                obj.upper() for obj in row.target_objects
                            )
                        ]
                        if open_path_questions:
                            raise ContractViolation("REACHABILITY_PATH_QUESTIONS_OPEN")
                    ready = self.projector.decision_input(
                        context,
                        category=turn.decision,
                        state=state,
                        turn=turn,
                        claim_material=claim_material,
                    )
                    claim_evidence = {
                        basis
                        for hypothesis in state.hypotheses
                        for binding in (*hypothesis.supports, *hypothesis.conflicts)
                        for ref in binding.basis_ids
                        if ref in session.delivered_claims
                        for basis in claim_material.get(ref, ())
                    }
                    candidate_result = admit_conclusion(
                        session.case,
                        turn,
                        context,
                        state,
                        ready,
                        {
                            row.evidence_id: row
                            for row in session.ledger.all_for_case(session.case.case_id)
                        },
                        {row.observation_id: row for row in session.committed_observations},
                        is_active=lambda ref: not session.ledger.invalidations(ref),
                        permitted=session.permits_general_source,
                        delivered=session.delivered_question_basis.__contains__,
                        claim_evidence=frozenset(claim_evidence),
                        require_hypothesis_evidence=False,
                        resolve_span=session.access.resolve_anchor_span if session.access else None,
                    )
                    require_independent_reports(
                        session, proposal.selected_hypotheses, proposal.report_refs,
                        self.projector.cognition_material, state=projected,
                    )
                    if self.validate_conclusion is not None:
                        self.validate_conclusion(candidate_result)
                    payload["proposal"] = candidate_result.proposal.model_dump(mode="json")
                    payload["host_checks"] = [
                        check.model_dump(mode="json") for check in ready.checks
                    ]
                    payload["host_admission"] = candidate_result.host_admission
                    completed = session.case.advance(CaseStatus.COMPLETED, result=candidate_result)
                    anchor_spans = {binding.span.span_id for binding in candidate_result.anchor_bindings.values()
                                    if binding.span is not None}

                    def validate_snapshot(tx: DomainTransaction) -> None:
                        if tool_call is not None:
                            self._require_response_snapshot(tx)
                        self.read_coordinator.persist_material(
                            tx, session.case.case_id, InMemoryObservationStore(), session.ledger
                        )
                        snapshot = evidence_version(
                            session.epochs, tx.evidence(session.case.case_id)
                        )
                        if snapshot != ready.evidence_version:
                            raise ContractViolation("DECISION_EVIDENCE_CHANGED")
                        if session.access is not None:
                            session.access.commit_assessment_windows(
                                tx, anchor_spans | disposition_spans
                            )
                        session.persist_budget(tx)

                    session.trace.append(
                        "diagnosis_turn", payload, completion=completed, commit=validate_snapshot
                    )
                    if session.access is not None:
                        session.access.assessment_windows_committed(anchor_spans)
                    session.case, session.formal_result = completed, candidate_result
                elif turn.decision is DiagnosisDecision.CONTINUE:
                    successor = session.case if no_change else session.case.advance(CaseStatus.RUNNING)

                    def commit_turn(tx: DomainTransaction) -> None:
                        if disposition_spans and session.access:
                            session.require_current_read_context(tx, ())
                            session.access.commit_assessment_windows(tx, disposition_spans)
                        if local_refs is not None:
                            self._require_response_snapshot(tx)
                        elif tool_call is not None:
                            session.require_current_read_context(tx, ())
                        if not no_change:
                            tx.replace(successor, session.case.revision)
                        if admitted_read is not None:
                            evidence_refs = (
                                action.request.evidence_refs
                                if isinstance(action, ReadNetworkDiagnosisAction)
                                else ()
                            )
                            session.require_current_read_context(tx, evidence_refs)
                            if admitted_read.reused_from is None:
                                session.budget.reserve(
                                    admitted_read.lease, {BudgetResource.NETWORK_READ: 1}
                                )
                        session.persist_budget(tx)

                    if admitted_read is not None:
                        payload.update(
                            case_revision=successor.revision,
                            read_request_id=admitted_read.request.request_id,
                            read_role="diagnosis.general",
                        )
                    if isinstance(action, DelegateScopingAction) or turn.verification_goal is not None:
                        payload["case_revision"] = successor.revision
                    budget_before_commit = deepcopy(session.budget)
                    previous_budget_revision = session.budget_revision
                    try:
                        if (
                            admitted_read is not None
                            and admitted_read.reused_from is None
                            and session.store is None
                        ):
                            session.budget.reserve(
                                admitted_read.lease, {BudgetResource.NETWORK_READ: 1}
                            )
                        session.trace.append("diagnosis_turn", payload, commit=commit_turn)
                    except Exception:
                        session.budget.__dict__.update(deepcopy(budget_before_commit.__dict__))
                        session.budget_revision = previous_budget_revision
                        raise
                    session.case = successor
                    if admitted_read is not None and isinstance(action, ReadNetworkDiagnosisAction):
                        session.pending_read = (action.request, admitted_read)
                    if admitted_read is not None and isinstance(action, ReadCliDiagnosisAction):
                        session.pending_cli_read = (action.request, admitted_read)
                    if isinstance(action, DelegateScopingAction):
                        session.pending_scoping = (
                            goal,
                            successor.revision,
                            f"diagnosis:{revision}",
                        )
                else:
                    def commit_stop(tx: DomainTransaction) -> None:
                        if disposition_spans and session.access:
                            session.require_current_read_context(tx, ())
                            session.access.commit_assessment_windows(tx, disposition_spans)
                        if tool_call is not None:
                            self._require_response_snapshot(tx)
                        session.persist_budget(tx)
                    session.trace.append("diagnosis_turn", payload, commit=commit_stop)
            except (
                BudgetExceeded,
                ContractViolation,
                PermissionDenied,
                UnsupportedCapability,
            ) as exc:
                if admitted_read is not None and admitted_read.lease in session.budget.reservations:
                    # A failure while journaling admission must never dispatch this read.
                    raise
                reason = str(exc)
                cli_issue = _cli_admission_issue(exc)
                if cli_issue is not None:
                    reason = str(cli_issue["reason"])
                elif isinstance(
                    action, (ReadNetworkDiagnosisAction, ReadCliDiagnosisAction)
                ) and isinstance(
                    exc,
                    (PermissionDenied, UnsupportedCapability),
                ):
                    code = (
                        "UNSUPPORTED_OPERATION"
                        if isinstance(exc, UnsupportedCapability)
                        else "READ_NOT_AUTHORIZED"
                    )
                    reason = f"{code}: {reason}"
                if reason.startswith("SQLite domain constraint failed"):
                    raise
                if reason.startswith(("CASE_REVISION_CONFLICT", "MODEL_CASE_CONTEXT_CHANGED")):
                    session.decision_conflict = True
                feedback: dict[str, JsonValue] = {
                    "stage": "HOST_ADMISSION",
                    "code": reason.partition(":")[0],
                    "reason": reason,
                    "selected_hypotheses": list(proposal.selected_hypotheses) if proposal else [],
                }
                if cli_issue is not None:
                    feedback.update(cli_issue)
                if isinstance(exc, ReferenceIssue):
                    feedback.update(exc.feedback())
                if feedback["code"] == "DIAGNOSIS_READ_UNKNOWN_HYPOTHESIS":
                    exploratory = not any(
                        row.assessment not in {"REFUTED", "RETIRED"}
                        for row in session.epistemic.summary().hypotheses
                    )
                    feedback.update(
                        field_path="hypothesis_refs",
                        available_hypothesis_refs=list[JsonValue](sorted(projected.hypothesis_refs)[:8]),
                        can_omit_hypothesis_refs=exploratory,
                        next_step=(
                            "Local aliases belong to their reasoning transaction. "
                            "A permitted exploratory read may omit hypothesis_refs. Committing an "
                            "active hypothesis can restrict reads until a valid HVA handoff. "
                            "Use its persisted refs in a separate verify_open request if appropriate."
                            if exploratory else
                            "Use persisted hypothesis refs. Local aliases belong to their transaction."
                        ),
                    )
                if activity is not None and feedback["code"] in {
                    "READ_NOT_AUTHORIZED",
                    "PERMISSION_DENIED",
                    "INVESTIGATION_ACTION_ALREADY_STALLED",
                }:
                    feedback["stalled_action"] = self.progress.note_stall(
                        activity,
                        reason.partition(":")[0],
                    )
                    feedback["next_step"] = self.progress.stall_guidance()
                if feedback["code"] == "INVESTIGATION_SWITCH_DEVICE_REQUIRED":
                    feedback["alternative_targets"] = list[JsonValue](
                        self.progress.stall_alternatives()
                    )
                    feedback["next_step"] = self.progress.stall_guidance()
                if feedback["code"] == "REACHABILITY_PATH_QUESTIONS_OPEN":
                    feedback["open_path_questions"] = list[JsonValue](open_path_questions)
                    feedback["next_step"] = (
                        "Investigate the listed path targets and resolve the questions with "
                        "current evidence. If a target is outside the material path, explain "
                        "its disposition. Use ABSTAIN if a material path gap remains."
                    )
                if isinstance(action, ConcludeAction) and proposal is not None:
                    selected = set(proposal.selected_hypotheses)
                    feedback["current_support"] = {
                        row.ref: [ref for basis in row.supports for ref in basis.basis_ids]
                        for row in state.hypotheses
                        if row.ref in selected
                    }
                    if feedback["code"] == "C1_NECESSARY_UNKNOWN_OPEN":
                        required = {
                            ref
                            for row in state.hypotheses
                            if row.ref in selected
                            for ref in row.necessary_unknown_refs
                        }
                        feedback["blocking_unknowns"] = [
                            {
                                "ref": row.ref,
                                "question": row.question,
                                "disposition": row.disposition,
                            }
                            for row in state.critical_unknowns
                            if row.ref in required and row.disposition != "ANSWERED"
                        ]
                if isinstance(exc, DiagnosisReadAlreadyObserved):
                    visible = {
                        row.evidence_id: row
                        for row in context.evidence_summary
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
            if session.access is not None:
                session.access.discard_assessment_windows()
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
                    link=link,
                    outcome="REJECTED",
                    status="ADMISSION_REJECTED",
                    error_code=verdict.reason.partition(":")[0],
                )
                payload["question_result"] = rejected_result.model_dump(mode="json")
            session.trace.append("diagnosis_turn_rejected", payload)
            if rejected_result is not None and any(
                row.question_id == rejected_result.link.question_id
                for row in context.epistemic_state.critical_unknowns
            ):
                session.latest_question_result = rejected_result
            return verdict.feedback
        if disposition_spans and session.access:
            session.access.assessment_windows_committed(disposition_spans)
            session.delivered_question_basis.update(disposition_spans)
        session.acknowledged_question_results.update(disposition_result_refs)
        for ref, pending in tuple(session.pending_question_results.items()):
            if pending.link.action_ref in session.acknowledged_question_results:
                del session.pending_question_results[ref]
        session.known_hypotheses.update(hypothesis.ref for hypothesis in turn.hypotheses)
        for hypothesis in turn.hypotheses:
            if hypothesis.knowledge_refs:
                session.skill_state.bind_hypothesis_knowledge(
                    hypothesis.ref, hypothesis.knowledge_refs
                )
        session.approved_turn = turn
        session.question_action = link
        if not no_change:
            session.latest_question_result = None
        session.pending_access = (
            (action.request, tool_call) if isinstance(action, InspectEvidenceDiagnosisAction) else None
        )
        session.pending_skill_load = (
            action.request if isinstance(action, LoadSkillDiagnosisAction) else None
        )
        # L4-P1：受理即写入持久认识状态（假设快照 + 关键未知生命周期）。
        before = session.epistemic
        session.epistemic = projected
        if isinstance(action, RecordReasoningAction):
            knowledge = set() if no_change else self.progress.committed_revisions(
                before.summary(), projected.summary(), projected.interpretations(),
            )
            if defer_progress:
                assert tool_call is not None
                self.pool_reasoning_progress[tool_call[0]] = knowledge
            else:
                self.progress.record_progress(outcome=action.kind, committed_knowledge=knowledge)
        return None

    def check_hypothesis_basis(
        self, ref: str, field: str, current_claims: Mapping[str, tuple[str, ...]], *,
        neutral: bool = False,
    ) -> None:
        session = self.session
        if ref.startswith(("topology:node:", "topology:edge:")):
            if not neutral:
                raise ReferenceIssue("STRUCTURE", "NO_DIRECTIONAL_BASIS", field, ref)
            basis = session.delivered_structure.get(ref)
            if basis is None or self.projector.structural_projection().citation_basis().get(ref) != basis:
                raise ReferenceIssue("STRUCTURE", "NOT_CURRENT_OR_DELIVERED", field, ref)
            return
        if ref.startswith("span:"):
            if session.access is None:
                raise ReferenceIssue("EVIDENCE_SPAN", "OUTSIDE_SCOPE", field, ref)
            session.access.resolve_span(ref, field, delivered=True)
            return
        if ref.startswith("assess:"):
            record = next((
                row
                for host, assignment in session.completed_assessments.values()
                for row in host.assessments(assignment)
                if row.assessment_id == ref
            ), None)
            applicable = ref in current_claims
            delivered = ref in session.delivered_claims
            if not applicable and record is not None and delivered and (
                neutral or record.proposal.assessment == "UNDETERMINED"
            ):
                records, _ = self.projector.assessment_records(session.completed_assessments.values())
                if ref in records:
                    if not neutral:
                        raise ReferenceIssue("ASSESSMENT", "NO_DIRECTIONAL_BASIS", field, ref)
                    applicable = True
            resolve_assessment(
                session.case.case_id, field, ref, record, applicable=applicable,
                delivered=delivered,
            )
            return
        if ref.startswith("ev:") or session.ledger.get(ref) is not None:
            session.resolve_general_evidence(ref, field)

    def execute_pool_batch(
        self,
        executor: DiagnosisActionExecutor,
        calls: tuple[tuple[str, str, InspectEvidenceDiagnosisAction], ...],
        revision: int,
        invocation: str,
    ) -> list[dict]:
        from anthill.diagnosis.general_diagnosis.native_tools import independent_pool_query

        if invocation in self.processed_pool_batches:
            raise ContractViolation("POOL_BATCH_ALREADY_PROCESSED")
        if not all(independent_pool_query(action) for _, _, action in calls):
            raise ContractViolation("POOL_BATCH_REQUIRES_INDEPENDENT_QUERIES")
        self.processed_pool_batches.add(invocation)
        session = self.session
        access = session.access
        start = self.projector.model_snapshot
        expected_revision = session.case.revision
        fixed_epochs = session.epochs.model_copy()
        known_cursors = [access is None or access.knows_cursor(action.request) for _, _, action in calls]
        new_refs = {
            ref
            for event in session.trace.events if event["kind"] == "diagnosis_turn"
            and event["payload"].get("invocation") == invocation
            for ref in (event["payload"].get("local_refs") or {}).values()
        }
        hard_stop = None
        has_pending_coverage = False
        empty_search = None
        ran_query = False
        results: list[dict] = []
        for (call_id, name, action), known_cursor in zip(calls, known_cursors, strict=True):
            item = {"call_id": call_id, "tool": name, "executed": False}
            hard_stop = hard_stop or self.progress.hard_stop()
            if session.read_seconds() <= 0:
                hard_stop = "LLM_CASE_DEADLINE"
            if hard_stop is None:
                try:
                    session.require_current_model_context()
                    session.refresh_projection_evidence()
                    version = evidence_version(
                        session.epochs, session.ledger.active_for_case(session.case.case_id),
                    )
                    if (
                        start is None or (not results and start[0] != expected_revision)
                        or session.case.revision != expected_revision
                        or (session.scope.revision, version) != start[1:]
                        or session.epochs != fixed_epochs
                    ):
                        raise ContractViolation("POOL_BATCH_CONTEXT_CHANGED")
                except ContractViolation:
                    hard_stop = "POOL_BATCH_CONTEXT_CHANGED"
            if hard_stop is not None:
                results.append({**item, "status": "SKIPPED", "code": hard_stop})
                continue
            selectors = getattr(action.request.root, "refs", ())
            if new_refs.intersection(selectors):
                results.append({**item, "status": "REJECTED", "code": "POOL_BATCH_FUTURE_REFERENCE"})
                continue
            if not known_cursor:
                results.append({**item, "status": "REJECTED", "code": "EVIDENCE_CURSOR_MISMATCH"})
                continue
            issue = self.review_turn(action, revision, None, tool_call=(invocation, call_id))
            if issue is not None:
                code = issue.get("code") if isinstance(issue, dict) else str(issue).partition(":")[0]
                results.append({**item, "status": "REJECTED", "code": code})
                if code in {"CASE_REVISION_CONFLICT", "DIAGNOSIS_READ_SCOPE_CHANGED"}:
                    hard_stop = "POOL_BATCH_CONTEXT_CHANGED"
                continue
            # The synchronous read-only admission above owns this administrative revision.
            expected_revision += 1
            ran_query = True
            assert access is not None
            new_material = executor.inspect_evidence(action.request, defer_progress=True)
            if access.exhausted_empty_search:
                empty_search = action.request.root.model_dump(mode="json", exclude_none=True)
                new_material = False
            if new_material:
                has_pending_coverage = True
                if not access.has_pending_raw:
                    self.pending_pool_metadata.add(call_id)
            state = access.detach_feedback()
            assert state is not None
            self.pool_feedback[call_id] = invocation, state, new_material
            status = state[0]["status"]
            results.append({
                **item, "status": status, "executed": status != "REJECTED",
                "access_attempted": True,
                **({"code": state[0]["code"]} if status == "REJECTED" else {}),
            })
        if not has_pending_coverage and empty_search is not None:
            self.progress.note_stall(empty_search, "EMPTY_ARCHIVE_SEARCH")
        knowledge = self.pool_reasoning_progress.pop(invocation, None)
        if has_pending_coverage:
            self.pending_pool_knowledge = knowledge or set()
            self.progress.pending_evidence_progress = True
        elif ran_query or knowledge is not None:
            self.progress.record_progress(
                outcome="EVIDENCE_ACCESS" if ran_query else "SUBMIT_REASONING_UPDATE",
                committed_knowledge=knowledge,
            )
        return results

    def note_general_delivery(
        self, payload: dict, invocation: str, tool_results: tuple[dict, ...] = (),
    ) -> None:
        session = self.session
        wire = payload.get("context_pack", {})
        note_claim_delivery(session.delivered_cognition_claims, wire.get("cognition_graph"))
        feedback = wire.get("evidence_access_feedback")
        topology = wire.get("topology", {})
        current = self.projector.structural_projection().citation_basis() if topology else {}
        for row in (*topology.get("nodes", ()), *topology.get("edges", ())):
            if isinstance(row, dict) and row.get("id") in current:
                session.delivered_structure[row["id"]] = current[row["id"]]
        if (
            self.projector.general_scoping is not None
            and (wire.get("scoping_result") or {}).get("delegation_id")
            == self.projector.general_scoping.delegation_id
            and self.projector.general_scoping.delegation_id != self.scoping.delivered_scoping_id
        ):
            session.trace.append(
                "scoping_diagnosis_context",
                {
                    "delegation_id": self.projector.general_scoping.delegation_id,
                    "case_revision": session.case.revision,
                    "diagnosis_revision": int(invocation.split(":")[1]),
                    "invocation": invocation,
                    "topology_refs": (wire.get("scoping_result") or {}).get("topology_refs", []),
                    "lead_refs": (wire.get("scoping_result") or {}).get("lead_refs", []),
                    "observation_refs": list(self.projector.general_scoping.observation_refs),
                    "evidence_refs": list(self.projector.general_scoping.evidence_refs),
                    "span_refs": list(self.projector.general_scoping.span_refs),
                },
            )
            self.scoping.delivered_scoping_id = self.projector.general_scoping.delegation_id
        delivered_feedback = [feedback]
        if session.access is not None:
            if self.progress.verification_settlement is not None:
                session.require_current_model_context()
            first_event = len(session.trace.events)
            windows = payload.get("evidence_working_set", [])
            new_refs = list(session.access.confirm_working_set(invocation, windows))
            new_refs.extend(session.access.delivered(feedback, invocation))
            metadata_delivered = (
                self.progress.pending_metadata_delivery and isinstance(feedback, dict)
                and feedback.get("status") in {"OK", "PARTIAL"}
            )
            for result in tool_results:
                if result.get("call_id") in self.pool_feedback:
                    sent = result.get("evidence_access_feedback")
                    if isinstance(sent, dict):
                        new_refs.extend(session.access.delivered(sent, invocation))
                        delivered_feedback.append(sent)
                        if result.get("call_id") in self.pending_pool_metadata:
                            metadata_delivered |= sent.get("status") in {"OK", "PARTIAL"}
                        if inspected := session.access.delivered_inspected_evidence(sent):
                            session.delivered_question_basis.add(inspected)
            self.pool_feedback.clear()
            self.pending_pool_metadata.clear()
            if self.progress.pending_evidence_progress:
                self.progress.pending_evidence_progress = False
                self.progress.pending_metadata_delivery = False
                if new_refs or metadata_delivered:
                    self.progress.consecutive_stalls = 0
                settle = self.progress.verification_settlement
                self.progress.verification_settlement = None
                settle = settle or partial(
                    self.progress.record_progress, outcome="EVIDENCE_ACCESS",
                    committed_knowledge=self.pending_pool_knowledge,
                )
                settle(
                    new_material=bool(new_refs) or metadata_delivered,
                    confirmed_coverage_bytes=sum(
                        amount
                        for event in session.trace.events[first_event:]
                        if event["kind"] == "evidence_window_delivered"
                        and isinstance(row := event["payload"], dict)
                        and row.get("epoch_match") == "MATCH"
                        and isinstance(amount := row.get("new_coverage_bytes"), int)
                    ),
                )
                self.pending_pool_knowledge.clear()
            if ref := session.access.delivered_inspected_evidence(feedback):
                session.delivered_question_basis.add(ref)
            for locator in self.dispatched_handoffs:
                session.verification_handoff_windows.pop(locator, None)
            self.dispatched_handoffs.clear()
        self.progress.round_invocation = invocation
        for item in delivered_feedback:
            if not isinstance(item, dict) or item.get("operation") != "query_topology":
                continue
            current = self.projector.structural_projection().citation_basis()
            nodes = (*item.get("nodes", ()), item.get("node"))
            edges = (*item.get("edges", ()), item.get("edge"))
            for row in (*nodes, *edges):
                if isinstance(row, dict) and row.get("id") in current:
                    session.delivered_structure[row["id"]] = current[row["id"]]
        if self.projector.general_knowledge:
            session.trace.append(
                "diagnosis_knowledge_delivered",
                {
                    "invocation": invocation,
                    "knowledge_refs": list(self.projector.general_knowledge),
                },
            )
        if self.projector.general_questions:
            session.trace.append(
                "diagnosis_question_context_delivered",
                {
                    "invocation": invocation,
                    "questions": self.projector.general_questions,
                },
            )
        if (
            self.projector.general_question_result is not None
            and (wire.get("question_result") or {}).get("link", {}).get("action_ref")
            == self.projector.general_question_result.link.action_ref
        ):
            session.delivered_question_results.add(
                self.projector.general_question_result.link.action_ref
            )
            if (
                self.projector.general_question_result.requires_disposition
                and self.projector.general_question_result.link.action_ref
                not in session.acknowledged_question_results
            ):
                session.pending_question_results[
                    self.projector.general_question_result.link.question_ref
                ] = self.projector.general_question_result
            if (
                self.projector.general_question_result.link.action == "VERIFY"
                and session.question_report is not None
                and session.question_report.agent_assessment is not None
                and session.question_report.agent_assessment.status in {"SUPPORTED", "REFUTED"}
            ):
                refs = set(session.question_report.agent_assessment.basis_assessment_refs)
                for row in session.question_report.accepted_assessments:
                    if row.direct_goal_answer and row.assessment_id in refs:
                        session.delivered_direct_assessments[row.assessment_id] = (
                            session.question_report.goal_id,
                            self.projector.general_question_result.link.question_id,
                        )
            session.trace.append(
                "diagnosis_question_result_delivered",
                {
                    "invocation": invocation,
                    "question_result": self.projector.general_question_result.model_dump(
                        mode="json"
                    ),
                },
            )
        # Config groups share fields but include a distinct Evidence ID per entry.
        evidence_rows = [
            ({**row["common"], **entry, "fact": {
                **row["common"].get("fact", {}), **entry.get("fact", {}),
            }} if row.get("group_type") == "shared_config_evidence" else entry)
            for row in wire.get("evidence_summary", [])
            for entry in (row["evidence"] if row.get("group_type") == "shared_config_evidence"
                          else [row])
        ]
        general_basis = {
            row["evidence_id"] for row in evidence_rows
            if row.get("active", True) and row.get("epoch_match") != "MISMATCH"
            and (fact := row.get("fact"))
            and (fact.get("kind") != "raw_cli" or (
                session.access and session.access.delivered_answer_receipts(row["observation_id"])
            ))
        }
        general_basis.update(
            row["finding"]["finding_id"] for row in wire.get("finding_summary", [])
        )
        if session.access:
            general_basis.update(
                row["span_id"] for row in wire.get("retained_spans", [])
                if session.access.delivered_span(row["span_id"], substantive=True)
            )
        if graph := wire.get("reasoning_graph"):
            session.delivered_claims.update(
                node["id"] for node in graph.get("nodes", []) if node["kind"] == "assessment_record"
            )
        if isinstance(report := payload.get("feedback"), dict):
            goal_id = report.get("goal_id")
            persisted = session.completed_reports.get(goal_id) if isinstance(goal_id, str) else None
            if persisted and persisted.report_ref:
                wire_report = report_wire(persisted)
                if report_matches_delivery(persisted, report):
                    session.trace.append("verification_report_delivered", {
                        **wire_report, "invocation": invocation,
                    })
            assessment_refs = [
                row["assessment_id"] for row in report.get("accepted_assessments", [])
                if row.get("proposal") and "assessment_id" in row
            ]
            if (
                not report.get("report_ref") and isinstance(goal_id, str)
                and "assignment_ref" in report and "stop_reason" in report
            ):
                session.trace.append("verification_status_delivered", {
                    "goal_id": goal_id, "assignment_ref": report.get("assignment_ref"),
                    "status": report.get("status"), "invocation": invocation,
                    "assessment_refs": assessment_refs,
                })
            session.delivered_claims.update(assessment_refs)
        session.delivered_question_basis.update(general_basis)
        for item in delivered_feedback:
            if session.access is None or not isinstance(item, dict):
                continue
            if isinstance(graph := item.get("reasoning_graph"), dict):
                session.delivered_claims.update(
                    node["id"]
                    for node in graph.get("nodes", [])
                    if node.get("kind") == "assessment_record"
                )
            retained = item.get("span")
            if isinstance(retained, dict) and isinstance(ref := retained.get("span_id"), str):
                if session.access.delivered_span(ref, substantive=True):
                    session.delivered_question_basis.add(ref)
            normalized = item.get("normalized_evidence")
            if isinstance(normalized, dict) and isinstance(
                ref := normalized.get("evidence_id"), str
            ):
                if (
                    item.get("active") and item.get("epoch_match") != "HISTORICAL"
                    and normalized.get("fact")
                ):
                    session.delivered_question_basis.add(ref)
        if session.access is not None:
            session.access.discard_feedback()

    def take_general_evidence(self) -> dict[str, JsonValue] | None:
        access = self.session.access
        return access.take_feedback(consume=False) if access is not None else None

    def action_receipt(self, action: DiagnosisAction) -> dict[str, JsonValue]:
        if isinstance(action, InspectEvidenceDiagnosisAction):
            feedback = self.take_general_evidence() or {}
            status = feedback.get("status", "UNAVAILABLE")
            return {"execution_status": status, "executed": status != "REJECTED",
                    "code": feedback.get("code")}
        if isinstance(action, (ReadNetworkDiagnosisAction, ReadCliDiagnosisAction)):
            feedback = self.session.read_feedback
            if feedback is not None:
                return {"execution_status": feedback.status.value, "executed": not feedback.reused,
                        "observation_id": feedback.observation_id}
        return {}

    def prepare_general_evidence(
        self, payload: dict, invocation: str, fits: Callable[[dict], bool],
        tool_results: list[dict] | None = None,
    ) -> dict:
        session = self.session
        session.refresh_projection_evidence()
        try:
            session.require_current_model_context()
        except ContractViolation as exc:
            raise ModelCallFailed("DIAGNOSIS_RETRY_CONTEXT_CHANGED") from exc
        current = self.projector.pack()
        snapshot = (
            session.case.revision, session.scope.revision,
            evidence_version(session.epochs, session.ledger.active_for_case(session.case.case_id)),
        )
        original = self.projector.model_context
        if (
            snapshot != self.projector.model_snapshot or original is None
            or current.authorized_investigation != original.authorized_investigation
            or current.observation_summary != original.observation_summary
            or current.evidence_summary != original.evidence_summary
            or current.retained_spans != original.retained_spans
        ):
            raise ModelCallFailed("DIAGNOSIS_RETRY_CONTEXT_CHANGED")
        access = session.access
        if access is None:
            return payload
        wire = dict(payload["context_pack"])
        payload = {**payload, "context_pack": wire}
        remaining = {
            resource.value: session.budget.available(resource) for resource in session.budget.limits
        }
        call_limit = payload.get("remaining_llm_calls")
        if isinstance(call_limit, int):
            calls = min(call_limit, remaining.get("LLM_CALL", call_limit))
            payload["remaining_llm_calls"] = calls
            remaining["LLM_CALL"] = max(0, calls - 1)
        terminal = payload.get("final_turn") is True
        payload["remaining_after_planned_dispatch"] = remaining
        access_options = wire.get("evidence_access_options")
        if isinstance(access_options, dict):
            wire["evidence_access_options"] = access_options = {
                **access_options, "raw_window_available_after_dispatch": False,
            }

        feedback = wire.get("evidence_access_feedback")
        if feedback is not None:
            feedback = access.prepare_delivery(feedback, invocation)
            wire["evidence_access_feedback"] = feedback
        batch_feedback = []
        for index, result in enumerate(tool_results or ()):
            if (binding := self.pool_feedback.get(result.get("call_id"))) is None:
                continue
            original_invocation, state, _ = binding
            checked = access.revalidate_detached(state, f"{invocation}:pool:{index}")[0]
            if checked.get("windows"):
                checked = {**checked, "windows": [
                    {**window, "tool_call_id": result["call_id"], "query_invocation": original_invocation}
                    for window in checked["windows"]
                ]}
            result["evidence_access_feedback"] = checked
            batch_feedback.append(checked)
        handoffs, handoff_ranges = self._general_handoffs(invocation)
        all_feedback = [row for row in (feedback, *batch_feedback, *handoffs) if row is not None]

        def fits_windows(windows: list[dict]) -> bool:
            if windows:
                payload["evidence_working_set"] = windows
            else:
                payload.pop("evidence_working_set", None)
            return fits(payload)

        windows = access.select_working_set(all_feedback, fits=fits_windows, terminal=terminal)
        if windows:
            payload["evidence_working_set"] = windows
        else:
            payload.pop("evidence_working_set", None)
        self.dispatched_handoffs.clear()
        for locator, bounds in handoff_ranges.items():
            observation_id, _, _ = locator
            covered = access.merge_ranges([
                (window["start_byte"], window["end_byte"]) for window in windows
                if window["observation_id"] == observation_id and window["stream"] == "stdout"
                and window.get("receipt_id")
            ])
            if any(left <= bounds[0] < bounds[1] <= right for left, right in covered):
                self.dispatched_handoffs.add(locator)
        if self.progress.verification_settlement is not None:
            if access.planned_new_handoff(windows):
                self.progress.pending_evidence_progress = True
                payload["decision_input"]["investigation_progress"][
                    "awaiting_evidence_confirmation"
                ] = True
            else:
                self.settle_unconfirmed_progress()
                progress = self.projector.investigation_progress(current)
                payload["decision_input"]["investigation_progress"] = progress
        raw_cost = sum(access.projection_bytes(row) for row in all_feedback) + access.raw_bytes({"windows": windows})
        remaining.update({key: value for key, value in access.remaining().items() if isinstance(value, int)})
        remaining["MODEL_RAW_BYTES"] -= raw_cost
        if isinstance(access_options, dict):
            access_options["raw_window_available_after_dispatch"] = (
                not terminal and session.allow_model_raw_output and all(
                    remaining[resource.value] > 0 for resource in (
                        BudgetResource.MODEL_RAW_BYTES, BudgetResource.ARCHIVE_SCAN_BYTES,
                        BudgetResource.EVIDENCE_ACCESS,
                    )
                )
            )
        return payload

    def settle_unconfirmed_progress(self) -> None:
        if self.progress.pending_evidence_progress or self.progress.verification_settlement:
            self.progress.pending_evidence_progress = False
            self.progress.pending_metadata_delivery = False
            settle = self.progress.verification_settlement
            self.progress.verification_settlement = None
            if settle:
                settle()
            else:
                self.progress.record_progress(
                    outcome="EVIDENCE_DELIVERY_UNCONFIRMED",
                    committed_knowledge=self.pending_pool_knowledge,
                )
            self.pending_pool_knowledge.clear()
            self.pending_pool_metadata.clear()

    def _general_handoffs(
        self, invocation: str,
    ) -> tuple[list[dict], dict[tuple[str, int, int | None], tuple[int, int]]]:
        access = self.session.access
        assert access is not None
        locators = dict.fromkeys(self.session.verification_handoff_windows)
        if (
            (handoff := self.projector.general_scoping) is not None
            and handoff.delegation_id != self.scoping.delivered_scoping_id
        ):
            raw_evidence = {
                row.observation_id for row in self.session.ledger.active_for_case(self.session.case.case_id)
                if row.fact.get("kind") == "raw_cli"
            }
            for row in self.session.committed_observations:
                if row.observation_id in handoff.observation_refs and (
                    row.observation_id in raw_evidence or row.status is not ObservationStatus.SUCCEEDED
                ):
                    locators[row.observation_id, 0, None] = None
            for ref in handoff.span_refs:
                if (span := access.visible_span(ref)) is not None and span.stream == "stdout":
                    if (span.observation_id, 0, None) not in locators or span.end_byte > MAX_WINDOW_BYTES:
                        locators[span.observation_id, span.start_byte, span.end_byte] = None
        sources = {row.observation_id: row for row in self.session.committed_observations}
        feedbacks = []
        staged = {}
        for index, locator in enumerate(locators):
            observation_id, start, end = locator
            row = sources.get(observation_id)
            if row is None or not self.session.permits_general_source(row):
                continue
            if (hint := access.archived_stdout_hint(observation_id, include_incomplete=True)) is None:
                continue
            if end is None:
                end = min(hint["captured_bytes"], MAX_WINDOW_BYTES)
            if digest := self.session.verification_handoff_windows.get(locator):
                coverage = access.stdout_coverage(observation_id, expected_digest=digest)
                if coverage is None or not any(
                    left < end and start < right for left, right in coverage["unread_ranges"]
                ):
                    self.session.verification_handoff_windows.pop(locator, None)
                    continue
            state = access.prepare_handoff(observation_id, end, start=start)
            if state is not None:
                feedback = access.revalidate_detached(state, f"{invocation}:handoff:{index}")[0]
                feedbacks.append({**feedback, "_projection_source": "HANDOFF"})
                if locator in self.session.verification_handoff_windows:
                    staged[locator] = start, end
        return feedbacks, staged

    def dispatch_general_evidence(
        self, payload: dict, invocation: str, tool_results: tuple[dict, ...] = (),
    ) -> None:
        access = self.session.access
        self.session.require_current_model_context()
        if access is not None:
            access.dispatch_working_set(
                invocation, payload.get("evidence_working_set", []),
                feedbacks=[row for row in (
                    payload["context_pack"].get("evidence_access_feedback"),
                    *(result.get("evidence_access_feedback") for result in tool_results),
                ) if isinstance(row, dict)],
            )
        self.session.trace.append("diagnosis_action_space_dispatched", {
            "invocation": invocation,
            "tools": payload.get("available_tools", []),
            "combinations": payload.get("call_combinations"),
            "required_stop": payload.get("required_stop"),
            "action_availability": (payload.get("decision_input") or {}).get("action_availability"),
            "planned_remaining": payload.get("remaining_after_planned_dispatch"),
            "actual_remaining": {
                resource.value: self.session.budget.available(resource)
                for resource in self.session.budget.limits
            },
        })
        if payload.get("replanning"):
            progress = payload["decision_input"]["investigation_progress"]
            self.progress.begin_replanning(progress["conditional_paths"], invocation)

    def record_correction(self, payload: dict[str, JsonValue]) -> None:
        session = self.session
        self.admission_state.update(payload)
        session.trace.append("diagnosis_correction", payload)
