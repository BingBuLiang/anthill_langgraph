"""Case-side authority and persistence for the diagnosis supervisor's tools."""

from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from copy import deepcopy
from sqlite3 import Error as SQLiteError
from typing import TYPE_CHECKING
from uuid import uuid4

from pydantic import JsonValue, ValidationError

from anthill.case.budget import BudgetLedger
from anthill.case.diagnosis_trace import DiagnosisTrace
from anthill.case.discovery import DiscoveryPass
from anthill.case.epistemic_history import KnowledgeProjection
from anthill.case.inventory import AttestedInventory
from anthill.case.orchestration.context_projector import (
    DiagnosisContextProjector,
    ScopingContext,
)
from anthill.case.orchestration.context_projector import (
    _approved_turn_detail_evidence_ids as _approved_turn_detail_evidence_ids,
)
from anthill.case.orchestration.decision_admission import (
    admit_conclusion,
    evidence_version,
    require_independent_assessments,
)
from anthill.case.orchestration.diagnosis_read import (
    DiagnosisReadAlreadyObserved,
)
from anthill.case.orchestration.dynamic_scoping import (
    SCOPING_SECONDS,
    InitialScopingLimits,
    derive_path_goal,
    scoping_goal_key,
    validate_scoping_goal,
)
from anthill.case.orchestration.epistemic_state import (
    EpistemicState,
)
from anthill.case.orchestration.finalizer import (
    _build_certainty_disclaimer as _build_certainty_disclaimer,
)
from anthill.case.orchestration.finalizer import (
    finalize_diagnosis,
)
from anthill.case.orchestration.progress import ProgressAndStallTracker
from anthill.case.orchestration.read_coordinator import (
    DiagnosisReadCoordinator,
)
from anthill.case.orchestration.scoping_runner import ScopingRunner
from anthill.case.orchestration.session import DiagnosisSession
from anthill.case.orchestration.turn_admission import (
    _AdmissionVerdict,
    _bind_interpretation_evidence_refs,
    _HypothesisUpdateViolation,
    _sorted_json_list,
)
from anthill.case.orchestration.turn_admission import (
    _bind_hypothesis_updates as _bind_hypothesis_updates,
)
from anthill.case.orchestration.turn_admission import (
    _cli_admission_issue as _cli_admission_issue,
)
from anthill.case.orchestration.turn_admission import (
    _review_turn as _review_turn,
)
from anthill.case.orchestration.turn_admission import (
    _span_reference_verdict as _span_reference_verdict,
)
from anthill.case.orchestration.verification_host import (
    VerificationHost,
)
from anthill.case.orchestration.verification_runner import (
    VERIFICATION_OPERATIONS as VERIFICATION_OPERATIONS,
)
from anthill.case.orchestration.verification_runner import (
    VerificationRunner,
    _bind_delivered_route_input,
)
from anthill.case.scoping import revise_scope
from anthill.case.sqlite_store import DomainTransaction
from anthill.contracts.case import CaseRecord, SymptomType
from anthill.contracts.commands import CaseRunResult
from anthill.contracts.context import CaseContext
from anthill.contracts.context_pack import (
    ContextEpochs,
    ContextPack,
    EpochMatch,
    HypothesisStateSummary,
    QuestionInvestigationResult,
)
from anthill.contracts.diagnosis import (
    DiagnosisResult,
    SkillLoadProposal,
)
from anthill.contracts.enums import (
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
from anthill.contracts.evidence_access import (
    EvidenceAction,
    ReadEvidenceAction,
    SearchEvidenceAction,
)
from anthill.contracts.goals import (
    VerificationAssignment,
    VerificationGoal,
    VerificationGoalProposal,
)
from anthill.contracts.scopes import InvestigationScope, InvestigationTarget, ScopeExpansionRequest
from anthill.contracts.scoping import (
    ScopingGoal,
)
from anthill.diagnosis.agents.structured import StructuredModel
from anthill.diagnosis.general_diagnosis.supervisor import (
    ConcludeAction,
    DelegateScopingAction,
    DiagnosisProposal,
    DiagnosisTurn,
    GeneralDiagnosisAgent,
    InspectEvidenceDiagnosisAction,
    LoadSkillDiagnosisAction,
    ReadCliDiagnosisAction,
    ReadNetworkDiagnosisAction,
    ReviseScopeAction,
    VerifyFormalAction,
    VerifyOpenAction,
)
from anthill.diagnosis.hypothesis_verification.tool import (
    VerificationCall,
)
from anthill.evidence.interpreter import ObservationInterpreter
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.evidence.observations import InMemoryObservationStore
from anthill.knowledge.skills import DEFAULT_SKILL_REGISTRY, SkillRegistry, SkillSessionState
from anthill.network.capabilities import (
    CapabilityRegistry,
)
from anthill.network.context import NetworkContextView
from anthill.network.gateway import GatekeepingReadGateway

if TYPE_CHECKING:
    from anthill.case.application import _Assembly

def _active_hypothesis_refs(hypotheses: Sequence[HypothesisStateSummary]) -> set[str]:
    return {
        row.ref for row in hypotheses
        if row.assessment not in {"REFUTED", "RETIRED"}
    }


def _has_relevant_assessment(
    hypotheses: Sequence[HypothesisStateSummary],
    sources: Iterable[tuple[VerificationHost, VerificationAssignment]],
    bindings: Mapping[str, tuple[tuple[str, int], ...]],
) -> bool:
    active = {row.ref: row.last_revision for row in hypotheses
              if row.ref in _active_hypothesis_refs(hypotheses)}
    for host, assignment in sources:
        bound = dict(bindings.get(assignment.assignment_ref, ()))
        if not any(ref in assignment.goal.hypothesis_refs and bound.get(ref) == revision
                   for ref, revision in active.items()):
            continue
        outcome = host.assessment_projection(assignment)
        if outcome is not None and any(
            row.assessment_id in outcome.applicable_assessment_refs
            for row in host.current_assessments(assignment)
        ):
            return True
    return False


def _has_completed_verification_handoff(events: Sequence[Mapping[str, object]]) -> bool:
    """Use durable assignment, start, and authoritative result records as proof."""
    issued: set[str] = set()
    started: set[str] = set()
    for event in events:
        payload = event.get("payload")
        if not isinstance(payload, Mapping):
            continue
        ref = payload.get("assignment_ref")
        if not isinstance(ref, str) or not ref or ref.startswith("unissued:"):
            continue
        kind = event.get("kind")
        if kind == "verification_assignment":
            issued.add(ref)
        elif kind == "verification_started" and ref in issued:
            started.add(ref)
        elif kind in {"verification_report", "verification_interrupted"} and ref in started:
            authority = event.get("epistemic_commit")
            if isinstance(authority, Mapping):
                assignment = authority.get("assignment")
                if isinstance(assignment, Mapping) and assignment.get("assignment_ref") == ref:
                    return True
    return False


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
    gate_gda_reads_until_first_handoff: bool = True,
) -> CaseRunResult:
    def gda_read_gate_blocked(hypotheses: Sequence[HypothesisStateSummary]) -> bool:
        active_refs = _active_hypothesis_refs(hypotheses)
        if not gate_gda_reads_until_first_handoff or not active_refs:
            return False
        if _has_completed_verification_handoff(session.trace.events):
            return False
        return not _has_relevant_assessment(
            hypotheses, session.completed_assessments.values(), session.hypothesis_bindings,
        )

    probe_gw = read_gateway(case, InMemoryObservationStore(), "diagnosis.general")
    device_platforms = frozenset(getattr(probe_gw, "_device_platforms", {}).values())
    skill_state = SkillSessionState(
        registry=skill_registry or DEFAULT_SKILL_REGISTRY,
        platforms=device_platforms,
        protocol_domains=frozenset(scope.protocol_domains),
        capabilities=capabilities,
        allowed_operations=frozenset(case.task.allowed_operations - case.task.denied_operations),
    )
    session = DiagnosisSession(
        case=case,
        scope=scope,
        case_context=case_context,
        network_context=network_context,
        capabilities=capabilities,
        epochs=epochs,
        ledger=ledger,
        trace=trace,
        store=trace.store,
        budget=budget,
        inventory=inventory,
        discovery=discovery,
        interpreter=ObservationInterpreter(capabilities),
        skill_state=skill_state,
        epistemic=EpistemicState(case_id=case.case_id),
        read_deadline=read_deadline,
        model_seconds=getattr(model, "remaining_seconds", lambda: None),
        allow_model_raw_output=allow_model_raw_output,
    )
    symptom_types = {symptom.symptom_type for symptom in session.case.task.goal.symptoms}
    model_calls_remaining = getattr(model, "remaining_calls", lambda: None)
    session.committed_observations = list(session.discovery.observations if session.discovery else ())
    scoping = ScopingContext()
    if session.store is not None:
        with session.store.transaction(write=False) as tx:
            session.committed_observations = list(tx.observations(session.case.case_id))
            scoping.history.extend(tx.scoping_results(session.case.case_id))
        if scoping.history:
            scoping.result = scoping.history[-1]
    progress = ProgressAndStallTracker(session, lambda: projector.pack())
    read_coordinator = DiagnosisReadCoordinator(
        session, progress, read_gateway, persist_material, read_wall_time_seconds,
        gda_read_gate_blocked,
    )


    installed_verification_operations = VERIFICATION_OPERATIONS & session.capabilities.operations
    verification_operations = (
        installed_verification_operations & session.case.task.allowed_operations
    ) - session.case.task.denied_operations
    running = session.case.advance(CaseStatus.RUNNING)
    if session.store is not None:
        with session.store.transaction() as tx:
            tx.replace(running, session.case.revision)
            tx.create_budget(session.case.case_id, "VERIFICATION", session.budget)
            tx.append_inventory(session.case.case_id, session.inventory)
    session.case = running
    projector = DiagnosisContextProjector(
        session, scoping, progress, gda_read_gate_blocked, probe_gw, capability_probe_issues,
    )


    session.access = session.local_access(
        f"diagnosis.general:{uuid4().hex}", session.read_seconds, carry_delivered_text=True,
        relations=projector.read_relation_projection, query_path=projector.query_path,
    )


    def accept_question_dispositions(
        turn: DiagnosisTurn, revision: int, context: ContextPack,
    ) -> tuple[list[dict[str, JsonValue]], list[str]]:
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
            related = session.pending_question_results.get(ref, result if ref == active_ref else None)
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
            direct = projector.direct_answer_basis(selected.get(ref), item.basis_refs)
            grounds: list[str] = [direct[0]] if direct else []
            covered = direct[1] if direct else set()
            for basis in item.basis_refs:
                if basis in covered:
                    continue
                if basis.startswith("obs:"):
                    ev_candidates = [
                        row.evidence_id for row in context.evidence_summary
                        if row.observation_id == basis and row.evidence_id in session.delivered_question_basis
                        and projector.question_basis_is_current(row.evidence_id, terminal)
                    ]
                    span_candidates = [
                        span.span_id for span in session.access.spans()
                        if span.observation_id == basis and span.span_id in session.delivered_question_basis
                        and projector.question_basis_is_current(span.span_id, terminal, verify_span=True)
                    ] if session.access is not None else []
                    receipt_candidates = (
                        list(session.access.delivered_answer_receipts(basis))
                        if session.access is not None else []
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
                        row.observation_id == basis for row in session.committed_observations
                    ) or any(row.observation_id == basis for row in context.observation_summary)
                    detail = (
                        "observation is archived/stale/unauthorized or has no delivered evidence/window"
                        if known_obs else "unknown observation_id"
                    )
                    raise ContractViolation(
                        f"INVALID_QUESTION_ANSWER_BASIS: {basis} ({detail}). Cite an active "
                        "delivered Evidence ID, substantive receipt_id/span_id, or current Finding ID."
                    )
                if session.access is not None and (receipts := session.access.delivered_answer_receipts(basis)):
                    grounds.extend(receipts)
                    continue
                if (
                    result is not None and result_received and session.question_report is not None
                    and basis in result.assessment_refs
                    and (completed := session.completed_assessments.get(session.question_report.goal_id)) is not None
                    and (assessment := completed[0].assessment_projection(completed[1])) is not None
                    and assessment.status in {"SUPPORTED", "REFUTED"}
                    and basis in assessment.basis_assessment_refs
                ):
                    admitted = next(
                        (row.proposal for row in session.question_report.accepted_assessments
                         if row.assessment_id == basis), None,
                    )
                    if admitted is not None:
                        sources = (*admitted.evidence_refs, *admitted.finding_refs, *admitted.span_refs)
                        if sources and all(
                            source in session.delivered_question_basis
                            and projector.question_basis_is_current(source, terminal, verify_span=True)
                            for source in sources
                        ):
                            grounds.extend(sources)
                            continue
                if (
                    basis.startswith("assess:") or basis not in session.delivered_question_basis
                    or not projector.question_basis_is_current(basis, terminal, verify_span=True)
                ):
                    valid_examples = [
                        *[
                            row.evidence_id for row in context.evidence_summary
                            if row.evidence_id in session.delivered_question_basis
                            and projector.question_basis_is_current(row.evidence_id, terminal)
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


    def review_turn(
        turn: DiagnosisProposal, revision: int, required_stop: str | None
    ) -> JsonValue | None:
        context = projector.pack()
        if isinstance(turn.action, (ConcludeAction, VerifyOpenAction, VerifyFormalAction, DelegateScopingAction)):
            if projector.model_snapshot is None:
                raise RuntimeError("Missing model input snapshot")
            current = projector.decision_input(context)
            authoritative_revision = session.case.revision
            if session.store is not None:
                with session.store.transaction(write=False) as tx:
                    authoritative_revision = tx.get(session.case.case_id).revision
            for field, proposed, actual in (
                ("CASE_REVISION", projector.model_snapshot[0], authoritative_revision),
                ("SCOPE_REVISION", projector.model_snapshot[1], session.scope.revision),
                ("EVIDENCE_VERSION", projector.model_snapshot[2], current.evidence_version),
            ):
                if proposed != actual:
                    if field == "CASE_REVISION":
                        session.decision_conflict = True
                    reason = f"DECISION_{field}_MISMATCH"
                    session.trace.append("diagnosis_turn_rejected", {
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
            session.trace.append("diagnosis_turn_rejected", {
                "diagnosis_revision": revision, "next_action": turn.next_action.value,
                "reason": reason, "admission_issue": feedback,
            })
            return feedback
        turn = turn.model_copy(update={"question_dispositions": ()})
        context = projector.pack()
        if projector.model_context is not None:
            turn = _bind_interpretation_evidence_refs(turn, context, projector.model_context, session.access)
        previous_snapshots = {
            item.ref: item
            for item in (
                track.current for track in session.epistemic._hypotheses.values() if track.history
            )
        }
        try:
            claim_material = projector.shared_claim_material(context)
            turn = _bind_hypothesis_updates(
                turn, previous_snapshots, context, projector.general_basis & session.delivered_question_basis,
                claim_material=claim_material, delivered_claims=session.delivered_claims,
            )
            if isinstance(turn.action, (VerifyOpenAction, VerifyFormalAction)):
                action = turn.action
                assert projector.model_context is not None
                proposal_context = projector.model_context
                known = {row.ref for row in proposal_context.epistemic_state.hypotheses} | {
                    row.ref for row in turn.hypotheses
                }
                if invalid := set(action.hypothesis_refs) - known:
                    raise ContractViolation(
                        "UNKNOWN_VERIFICATION_HYPOTHESIS: " + ", ".join(sorted(invalid))
                    )
                unknowns = {
                    row.ref for row in proposal_context.epistemic_state.critical_unknowns
                    if row.disposition == "OPEN"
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
                        span_refs=tuple(row.span_id for row in proposal_context.retained_spans[:8]),
                    ),
                    requested_operation=(
                        action.requested_operation
                        if isinstance(action, VerifyFormalAction) else None
                    ),
                    targets=action.targets,
                )
                call = _bind_delivered_route_input(
                    call, evidence, session.delivered_question_basis, session.case, session.scope, session.ledger, session.epochs,
                )
                turn = turn.model_copy(update={"bound_verification_call": call})
            if isinstance(turn.action, ConcludeAction):
                assert projector.model_snapshot is not None
                turn = turn.model_copy(update={"decision_proposal": turn.action.to_decision_proposal(
                    case_revision=projector.model_snapshot[0], scope_revision=projector.model_snapshot[1],
                    evidence_version=projector.model_snapshot[2],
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
            session.trace.append("diagnosis_turn_rejected", {
                "diagnosis_revision": revision, "next_action": turn.next_action.value,
                "reason": reason, "admission_issue": feedback,
            })
            return feedback
        verdict = _review_turn(
            turn,
            context=context,
            task=session.case.task,
            known_hypotheses=session.known_hypotheses,
            revision=revision,
            required_stop=required_stop,
        )
        if verdict is None:
            verdict = _span_reference_verdict(turn, context, session.access, projector.model_context)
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
            if verdict is None:
                # Reject cyclic candidate interpretation dependencies (DFS)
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
            activity = read_coordinator.read_identity(action.request)
        elif isinstance(action, InspectEvidenceDiagnosisAction) and isinstance(
            action.request.root, SearchEvidenceAction,
        ):
            activity = action.request.root.model_dump(mode="json", exclude_none=True)
        if verdict is None and isinstance(action, InspectEvidenceDiagnosisAction) and session.access is None:
            reason = "EVIDENCE_ACCESS_UNAVAILABLE"
            verdict = _AdmissionVerdict(reason=reason, feedback=reason)
        if verdict is None:
            turn = turn.model_copy(update={
                field: tuple(item.model_copy(update={
                    "knowledge_refs": tuple(
                        session.skill_state.resolve_knowledge_ref(ref) or ref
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
        )
        payload.update(decision=turn.decision.value, next_action=turn.next_action.value)
        proposal = turn.decision_proposal
        projected = deepcopy(session.epistemic)
        candidate_result = None
        admitted_read = None
        link = None
        open_path_questions: list[dict[str, JsonValue]] = []
        if verdict is None:
            try:
                if activity is not None and progress.stall_key(activity) in progress.stalled_actions:
                    raise ContractViolation("INVESTIGATION_ACTION_ALREADY_STALLED")
                if activity is not None and progress.stall_alternatives():
                    targets = progress.activity_devices(activity)
                    if targets and set(targets) <= set(progress.stalled_devices):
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
                if (isinstance(action, (ReadNetworkDiagnosisAction, ReadCliDiagnosisAction))
                        and gda_read_gate_blocked(state.hypotheses)):
                    raise ContractViolation("GDA_READS_AWAIT_FIRST_HANDOFF")
                if isinstance(action, ReadNetworkDiagnosisAction):
                    admitted_read = read_coordinator.prepare_read(
                        action.request, context, set(projected.hypothesis_refs), session.read_seconds(),
                    )
                if isinstance(action, ReadCliDiagnosisAction):
                    admitted_read = read_coordinator.prepare_cli_read(
                        action.request, context, set(projected.hypothesis_refs), session.read_seconds(),
                    )
                if isinstance(action, DelegateScopingAction):
                    goal = ScopingGoal(
                        **action.goal.model_dump(), expected_result=action.goal.objective,
                        hypothesis_refs=tuple(sorted(projected.hypothesis_refs))[:4],
                    )
                    goal = goal.model_copy(update={"path_goal": derive_path_goal(goal)})
                    scoped_refs = projector.structural_projection(session.current_pairs()).groups
                    visible_observations = {
                        row.observation_id for row in session.committed_observations
                        if session.permits_relation_source(row)
                    }
                    validate_scoping_goal(
                        goal, session.case.task, projected.hypothesis_refs,
                        visible_observations,
                        {row.source.record_ref for group in scoped_refs for row in group.rows},
                        {
                            ref for ref in goal.evidence_refs
                            if (record := session.ledger.get(ref)) is not None
                            and record.case_id == session.case.case_id
                            and record.observation_id in visible_observations
                        },
                        session.access,
                    )
                    if session.read_seconds() <= 0:
                        raise ContractViolation("SCOPING_DEADLINE")
                    remaining = model_calls_remaining()
                    if remaining is not None and remaining < 2:
                        raise ContractViolation("SCOPING_REQUIRES_DIAGNOSIS_FOLLOW_UP")
                    previous_snapshot = scoping_runner.previous_delegations.get(scoping_goal_key(goal))
                    if (
                        previous_snapshot is not None
                        and previous_snapshot == scoping_runner.scoping_snapshot(goal.path_goal)
                    ):
                        raise ContractViolation("SCOPING_GOAL_ALREADY_INVESTIGATED")
                    payload["scoping_delegation_id"] = f"scoping:{session.case.case_id}:{session.case.revision + 1}"
                    payload["parent_action_id"] = f"diagnosis:{revision}"
                if proposal is not None:
                    current_input = projector.decision_input(context)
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
                        ref for hypothesis in state.hypotheses if hypothesis.ref in selected
                        for ref in hypothesis.necessary_unknown_refs
                    }
                    if necessary - {row.ref for row in state.critical_unknowns if row.disposition == "ANSWERED"}:
                        raise ContractViolation("C1_NECESSARY_UNKNOWN_OPEN")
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
                            if row.disposition == "OPEN"
                            and selected.intersection(row.hypothesis_refs)
                            and other_devices.intersection(obj.upper() for obj in row.target_objects)
                        ]
                        if open_path_questions:
                            raise ContractViolation("REACHABILITY_PATH_QUESTIONS_OPEN")
                    ready = projector.decision_input(
                        context, category=turn.decision, state=state, turn=turn,
                        claim_material=claim_material,
                    )
                    claim_evidence = {
                        basis for hypothesis in state.hypotheses
                        for binding in (*hypothesis.supports, *hypothesis.conflicts)
                        for ref in binding.basis_ids if ref in session.delivered_claims
                        for basis in claim_material.get(ref, ())
                    }
                    candidate_result = admit_conclusion(
                        session.case, turn, context, state, ready,
                        {
                            row.evidence_id: row for row in session.ledger.active_for_case(session.case.case_id)
                            if row.fact.get("kind") != "raw_cli"
                            or row.evidence_id in session.delivered_question_basis | claim_evidence
                        },
                        {row.observation_id: row for row in session.committed_observations},
                    )
                    records, _ = projector.assessment_records(session.completed_assessments.values())
                    require_independent_assessments(
                        (row for row in state.hypotheses if row.ref in selected),
                        records, session.delivered_claims, claim_material,
                        session.assessment_hypothesis_meanings,
                        {key: dict(value) for key, value in session.hypothesis_bindings.items()},
                        state,
                    )
                    if validate_conclusion is not None:
                        validate_conclusion(candidate_result)
                    payload["proposal"] = proposal.model_dump(mode="json")
                    payload["host_checks"] = [
                        check.model_dump(mode="json") for check in ready.checks
                    ]
                    payload["host_admission"] = candidate_result.host_admission
                    completed = session.case.advance(CaseStatus.COMPLETED, result=candidate_result)

                    def validate_snapshot(tx: DomainTransaction) -> None:
                        persist_material(tx, session.case.case_id, InMemoryObservationStore(), session.ledger)
                        snapshot = evidence_version(session.epochs, tx.evidence(session.case.case_id))
                        if snapshot != ready.evidence_version:
                            raise ContractViolation("DECISION_EVIDENCE_CHANGED")

                    session.trace.append("diagnosis_turn", payload, completion=completed,
                                 commit=validate_snapshot)
                    session.case, session.formal_result = completed, candidate_result
                elif turn.decision is DiagnosisDecision.CONTINUE:
                    successor = session.case.advance(CaseStatus.RUNNING)
                    def commit_turn(tx: DomainTransaction) -> None:
                        tx.replace(successor, session.case.revision)
                        if admitted_read is not None:
                            evidence_refs = (
                                action.request.evidence_refs
                                if isinstance(action, ReadNetworkDiagnosisAction) else ()
                            )
                            session.require_current_read_context(tx, evidence_refs)
                            if admitted_read.reused_from is None:
                                session.budget.reserve(admitted_read.lease, {BudgetResource.NETWORK_READ: 1})
                        session.persist_budget(tx)

                    if admitted_read is not None:
                        payload.update(
                            case_revision=successor.revision,
                            read_request_id=admitted_read.request.request_id,
                            read_role="diagnosis.general",
                        )
                    if isinstance(action, DelegateScopingAction):
                        payload["case_revision"] = successor.revision
                    budget_before_commit = deepcopy(session.budget)
                    previous_budget_revision = session.budget_revision
                    try:
                        if admitted_read is not None and admitted_read.reused_from is None and session.store is None:
                            session.budget.reserve(admitted_read.lease, {BudgetResource.NETWORK_READ: 1})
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
                            goal, successor.revision, f"diagnosis:{revision}",
                        )
                else:
                    session.trace.append("diagnosis_turn", payload, commit=session.persist_budget)
            except (
                BudgetExceeded, ContractViolation, PermissionDenied, UnsupportedCapability,
            ) as exc:
                if admitted_read is not None and admitted_read.lease in session.budget.reservations:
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
                    session.decision_conflict = True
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
                        feedback["stalled_action"] = progress.note_stall(
                            activity, reason.partition(":")[0],
                        )
                        feedback["next_step"] = progress.stall_guidance()
                    if feedback["code"] == "INVESTIGATION_SWITCH_DEVICE_REQUIRED":
                        feedback["alternative_targets"] = list[JsonValue](progress.stall_alternatives())
                        feedback["next_step"] = progress.stall_guidance()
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
                            for row in state.hypotheses if row.ref in selected
                        }
                        if feedback["code"] == "C1_NECESSARY_UNKNOWN_OPEN":
                            required = {
                                ref for row in state.hypotheses if row.ref in selected
                                for ref in row.necessary_unknown_refs
                            }
                            feedback["blocking_unknowns"] = [
                                {
                                    "ref": row.ref, "question": row.question,
                                    "disposition": row.disposition,
                                }
                                for row in state.critical_unknowns
                                if row.ref in required and row.disposition != "ANSWERED"
                            ]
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
            session.trace.append("diagnosis_turn_rejected", payload)
            if rejected_result is not None and any(
                row.question_id == rejected_result.link.question_id
                for row in context.epistemic_state.critical_unknowns
            ):
                session.latest_question_result = rejected_result
            return verdict.feedback
        session.acknowledged_question_results.update(disposition_result_refs)
        for ref, pending in tuple(session.pending_question_results.items()):
            if pending.link.action_ref in session.acknowledged_question_results:
                del session.pending_question_results[ref]
        session.known_hypotheses.update(hypothesis.ref for hypothesis in turn.hypotheses)
        for hypothesis in turn.hypotheses:
            if hypothesis.knowledge_refs:
                session.skill_state.bind_hypothesis_knowledge(hypothesis.ref, hypothesis.knowledge_refs)
        session.approved_turn = turn
        session.question_action = link
        session.latest_question_result = None
        session.pending_verification = (turn, revision) if turn.verify_call is not None else None
        session.pending_access = action.request if isinstance(action, InspectEvidenceDiagnosisAction) else None
        session.pending_skill_load = action.request if isinstance(action, LoadSkillDiagnosisAction) else None
        # L4-P1：受理即写入持久认识状态（假设快照 + 关键未知生命周期）。
        session.epistemic = projected
        return None


    progress.known_context = progress.trusted_context(projector.pack())


    def inspect_evidence(action: EvidenceAction) -> None:
        approved, session.pending_access = session.pending_access, None
        if session.access is None or approved != action:
            raise ContractViolation("EVIDENCE_ACCESS_TURN_NOT_COMMITTED")
        new_material = session.access.execute(action)
        if isinstance(action.root, SearchEvidenceAction) and session.access.exhausted_empty_search:
            progress.note_stall(action.root.model_dump(mode="json", exclude_none=True), "EMPTY_ARCHIVE_SEARCH")
            new_material = False
        elif new_material:
            progress.consecutive_stalls = 0
        progress.record_progress(outcome="EVIDENCE_ACCESS", new_material=new_material)

    def execute_load_skill(proposal: SkillLoadProposal) -> None:
        approved, session.pending_skill_load = session.pending_skill_load, None
        if approved != proposal:
            raise ContractViolation("SKILL_LOAD_TURN_NOT_COMMITTED")
        before = {session.skill_state.canonical_ref(item) for item in session.skill_state.slices()[0]}
        status = load_skill(proposal, session.skill_state, session.known_hypotheses, "diagnosis.general")
        after = {session.skill_state.canonical_ref(item) for item in session.skill_state.slices()[0]}
        progress.record_progress(outcome=f"SKILL_{status}", new_material=bool(after - before))

    def load_skill(
        proposal: SkillLoadProposal, state: SkillSessionState, hypotheses: Collection[str],
        actor: str,
    ) -> str:
        if proposal.skill_id is not None:
            fb = state.load(
                proposal.skill_id,
                proposal.section,
                active_hypothesis_refs=sorted(hypotheses),
                remaining_case_loads=session.skill_state.max_load_calls - session.case_skill_loads,
            )
            if fb.status == "LOADED":
                session.case_skill_loads += 1
            session.trace.append("skill_loaded", {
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
            session.trace.append("skill_discovered", {
                "actor": actor,
                "query": proposal.query,
                "matches": len(fb.matching_skills),
                **state.metrics,
            })
        return fb.status

    async def review_scope(proposal: ReviseScopeAction | ScopeExpansionRequest) -> str:
        request = (
            proposal.to_scope_expansion_request(
                request_id=f"scope-req:{session.case.case_id}:{session.case.revision}",
                goal_id=f"diagnosis:{session.case.case_id}",
                case_id=session.case.case_id,
                current_scope_ref=session.scope.scope_id,
            )
            if isinstance(proposal, ReviseScopeAction)
            else proposal
        )
        lease = f"scope:{request.request_id}"
        quota = {BudgetResource.SCOPE_PIVOT: 1}
        try:
            if set(request.supporting_evidence_refs) - session.active_evidence_ids():
                raise ContractViolation("INVALID_SCOPE_EVIDENCE_REFS")
            candidate = revise_scope(session.scope, request, task=session.case.task)
            if candidate == session.scope:
                progress.record_progress()
                return "SCOPE_UNCHANGED"
            session.budget.reserve(lease, quota)
            session.budget.commit(lease, quota)
        except (BudgetExceeded, ContractViolation, PermissionDenied) as exc:
            session.trace.append("scope_review", {"request_id": request.request_id, "reason": str(exc)})
            progress.record_progress()
            return str(exc)

        def persist_scope(tx: DomainTransaction) -> None:
            tx.replace_scope(candidate, expected_revision=session.scope.revision)
            session.persist_budget(tx)

        session.trace.append("scope_revised", candidate.model_dump(mode="json"), commit=persist_scope)
        session.scope = candidate
        for host in session.assignment_hosts:
            revised = host.revise_scope(session.scope)
            if revised:
                session.trace.append("verification_obligations_revised", {
                    "scope_ref": session.scope.scope_id, "scope_revision": session.scope.revision,
                    "obligations": [item.model_dump(mode="json") for item in revised],
                })
        session.assignment_hosts.clear()
        session.current.clear()
        progress.record_progress(scope_changed=True)
        return f"SCOPE_REVISED: {session.scope.scope_id} revision {session.scope.revision}"


    admission_state: dict[str, JsonValue] = {"consecutive_rejections": 0}

    def record_correction(payload: dict[str, JsonValue]) -> None:
        admission_state.update(payload)
        session.trace.append("diagnosis_correction", payload)

    handoff_states: list[object] = []

    def note_general_delivery(feedback: object, invocation: str) -> None:
        if projector.general_scoping is not None and projector.general_scoping.delegation_id != scoping_runner.delivered_scoping_id:
            session.trace.append("scoping_diagnosis_context", {
                "delegation_id": projector.general_scoping.delegation_id,
                "case_revision": session.case.revision,
                "diagnosis_revision": int(invocation.removeprefix("diagnosis:")),
                "network_revision": session.network_context.revision,
                "invocation": invocation,
                "relation_refs": [row.relation_id for row in projector.general_scoping.relations],
                "candidate_refs": list(projector.general_scoping_candidates),
                "observation_refs": list(projector.general_scoping.observation_refs),
                "evidence_refs": list(projector.general_scoping.evidence_refs),
                "span_refs": list(projector.general_scoping.span_refs),
            })
            scoping_runner.delivered_scoping_id = projector.general_scoping.delegation_id
        if session.access is not None:
            session.access.delivered(feedback, invocation)
            for state in handoff_states:
                session.access.deliver_detached(state, invocation)
            handoff_states.clear()
        if projector.general_knowledge:
            session.trace.append("diagnosis_knowledge_delivered", {
                "invocation": invocation, "knowledge_refs": list(projector.general_knowledge),
            })
        if projector.general_questions:
            session.trace.append("diagnosis_question_context_delivered", {
                "invocation": invocation, "questions": projector.general_questions,
            })
        if projector.general_question_result is not None:
            session.delivered_question_results.add(projector.general_question_result.link.action_ref)
            if (projector.general_question_result.requires_disposition
                    and projector.general_question_result.link.action_ref not in session.acknowledged_question_results):
                session.pending_question_results[projector.general_question_result.link.question_ref] = (
                    projector.general_question_result
                )
            if (
                projector.general_question_result.link.action == "VERIFY" and session.question_report is not None
                and session.question_report.agent_assessment is not None
                and session.question_report.agent_assessment.status in {"SUPPORTED", "REFUTED"}
            ):
                refs = set(session.question_report.agent_assessment.basis_assessment_refs)
                for row in session.question_report.accepted_assessments:
                    if row.direct_goal_answer and row.assessment_id in refs:
                        session.delivered_direct_assessments[row.assessment_id] = (
                            session.question_report.goal_id, projector.general_question_result.link.question_id,
                        )
            session.trace.append("diagnosis_question_result_delivered", {
                "invocation": invocation,
                "question_result": projector.general_question_result.model_dump(mode="json"),
            })
        if session.access is not None and projector.model_context is not None:
            projector.general_basis.update(
                row.evidence_id for row in projector.model_context.evidence_summary
                if row.active and row.epoch_match is not EpochMatch.MISMATCH
                and row.fact.get("kind") == "raw_cli"
                and session.access.delivered_answer_receipts(row.observation_id)
            )
        if projector.model_context is not None and projector.model_context.reasoning_graph is not None:
            session.delivered_claims.update(
                node.id for node in projector.model_context.reasoning_graph.nodes if node.kind == "assessment_record"
            )
        session.delivered_question_basis.update(projector.general_basis)
        if session.access is not None and isinstance(feedback, dict):
            if isinstance(graph := feedback.get("reasoning_graph"), dict):
                session.delivered_claims.update(
                    node["id"] for node in graph.get("nodes", [])
                    if node.get("kind") == "assessment_record"
                )
            retained = feedback.get("span")
            if isinstance(retained, dict) and isinstance(ref := retained.get("span_id"), str):
                if session.access.delivered_span(ref, substantive=True):
                    session.delivered_question_basis.add(ref)
            normalized = feedback.get("normalized_evidence")
            if isinstance(normalized, dict) and isinstance(ref := normalized.get("evidence_id"), str):
                if feedback.get("active") and feedback.get("epoch_match") != "HISTORICAL":
                    session.delivered_question_basis.add(ref)

    def carry_general_evidence(
        feedback: dict[str, JsonValue] | None, invocation: str,
    ) -> list[dict[str, JsonValue]]:
        if session.access is None or session.read_seconds() <= 0:
            return []
        windows = session.access.carried_windows(feedback, require_distinct_devices=True)
        session.access.dispatch_carried_windows(invocation, windows)
        # Do not overwrite a pending model-requested evidence response. Each handoff
        # read is independently acquired by the general actor and acknowledged only
        # after the model invocation succeeds.
        handoff_states.clear()
        if feedback is not None or scoping.result is None:
            return windows
        context = projector.pack()
        applicable = {
            row.observation_id for row in context.evidence_summary
            if row.active and row.epoch_match is EpochMatch.MATCH
            and row.fact.get("kind") == "raw_cli"
            and row.evidence_id in scoping.result.evidence_refs
            and row.observation_id in scoping.result.observation_refs
        }
        for observation_id in scoping.result.observation_refs:
            if (observation_id not in applicable
                    or session.access.delivered_answer_receipts(observation_id)):
                continue
            hint = session.access.archived_stdout_hint(observation_id)
            if hint is None or not 0 < hint["captured_bytes"] <= 2048:
                continue
            session.access.execute(EvidenceAction(root=ReadEvidenceAction(
                observation_ids=(observation_id,), stream="stdout",
                byte_range=(0, hint["captured_bytes"]),
            )))
            state = session.access.detach_feedback()
            if state is None:
                continue
            state = session.access.revalidate_detached(state)
            projection = state[0]
            if projection.get("status") != "OK":
                continue
            handoff_states.append(state)
            windows.extend(projection.get("windows", []))
            if len(handoff_states) >= 4:
                break
        return windows


    scoping_runner = ScopingRunner(
        session, projector, progress, read_coordinator, model, probe_gw,
        initial_scoping, delegated_scoping_seconds, model_calls_remaining, load_skill,
    )

    try:
        if session.access is not None:
            session.access.reasoning_graph = lambda refs: projector.reasoning_graph(projector.pack(), refs=refs)
        await scoping_runner.initialize_scoping()
        verification = VerificationRunner(
            session, progress, read_coordinator, model, assemble, probe_gw, max_rounds,
            installed_verification_operations, verification_operations,
            projector, load_skill,
        )


        stop = await GeneralDiagnosisAgent(model).run(
            context_pack=lambda: (context := projector.pack()).model_copy(update={
                "reasoning_graph": projector.reasoning_graph(context) if session.completed_assessments else None,
            }),
            verify_hypothesis=verification.execute_verification,
            verification_operations=verification_operations,
            revise_scope=review_scope,
            read_network=read_coordinator.execute_read,
            read_cli=read_coordinator.execute_cli_read,
            load_skill=execute_load_skill,
            inspect_evidence=inspect_evidence,
            delegate_scoping=scoping_runner.delegate_scoping,
            evidence_input=session.access.take_feedback if session.access else lambda: None,
            evidence_delivered=note_general_delivery,
            carry_evidence=carry_general_evidence,
            review_turn=review_turn,
            required_stop=progress.required_stop,
            committed_hypothesis_refs=lambda: sorted(session.known_hypotheses),
            delivered_hypothesis_findings=lambda: session.delivered_question_basis,
            record_correction=record_correction,
            decision_input=projector.model_input,
        )
    except Exception as exc:
        if session.formal_result is not None:
            raise
        # Keep the first engineering failure if SQLite also cannot record it.
        try:
            session.persist_failure(exc)
        except (SQLiteError, ContractViolation):
            raise exc from None
        return CaseRunResult(
            case_id=session.case.case_id,
            status=CaseStatus.FAILED,
            rendered_answer=f"FAILED: {exc}",
            diagnosis_trace=tuple(session.trace.events),
        )

    return finalize_diagnosis(
        stop=stop,
        formal_result=session.formal_result,
        get_case=lambda: session.case,
        scope=session.scope,
        ledger=session.ledger,
        trace=session.trace,
        budget=session.budget,
        epochs=session.epochs,
        epistemic=session.epistemic,
        approved_turn=session.approved_turn,
        access=session.access,
        skill_state=session.skill_state,
        committed_observations=session.committed_observations,
        completed_assessments=session.completed_assessments,
        completed_reports=session.completed_reports,
        hypothesis_bindings=session.hypothesis_bindings,
        epistemic_commits=session.epistemic_commits,
        historical_findings=session.historical_findings,
        archive_failed=session.archive_failed,
        no_progress=progress.no_progress,
        consecutive_rejections=admission_state["consecutive_rejections"],
        persist_material=persist_material,
        persist_budget=session.persist_budget,
        pack=projector.pack,
        current_epistemic=projector.current_epistemic,
        decision_input=projector.decision_input,
        current_pairs=session.current_pairs,
    )
