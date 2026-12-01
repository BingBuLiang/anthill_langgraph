"""Case-side authority and persistence for the diagnosis supervisor's tools."""

from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from copy import deepcopy
from sqlite3 import Error as SQLiteError
from time import monotonic
from typing import TYPE_CHECKING
from uuid import uuid4

from pydantic import JsonValue, ValidationError

from anthill.case.budget import BudgetLedger
from anthill.case.context_pack import build_context_pack
from anthill.case.diagnosis_trace import DiagnosisTrace
from anthill.case.discovery import DiscoveryPass
from anthill.case.epistemic_history import KnowledgeProjection
from anthill.case.evidence_access import ACCESS_LIMITS, EvidenceAccess
from anthill.case.inventory import AttestedInventory, DeviceCapabilityApplicability
from anthill.case.orchestration.decision_admission import (
    admit_conclusion,
    evidence_version,
    require_independent_assessments,
)
from anthill.case.orchestration.diagnosis_read import (
    DiagnosisReadAlreadyObserved,
)
from anthill.case.orchestration.dynamic_scoping import (
    INITIAL_DIAGNOSIS_READ_RESERVE,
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
    project_hypothesis_basis,
)
from anthill.case.orchestration.explanation_graph import (
    build_decision_input,
    build_explanation_graph,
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
    _complete_stdout_digest,
)
from anthill.case.orchestration.session import DiagnosisSession
from anthill.case.orchestration.turn_admission import (
    _AdmissionVerdict,
    _bind_interpretation_evidence_refs,
    _HypothesisUpdateViolation,
    _sorted_json_list,
)
from anthill.case.orchestration.turn_admission import (
    _approved_turn_detail_evidence_ids as _approved_turn_detail_evidence_ids,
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
    HypothesisStateSummary,
    QuestionInvestigationResult,
)
from anthill.contracts.diagnosis import (
    CliReadProposal,
    DiagnosisReadProposal,
    DiagnosisResult,
    SkillLoadProposal,
)
from anthill.contracts.enums import (
    BudgetResource,
    CaseStatus,
    DiagnosisDecision,
    ObjectType,
    ObservationStatus,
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
    EvidenceAction,
    ReadEvidenceAction,
    SearchEvidenceAction,
)
from anthill.contracts.explanation import DiagnosisDecisionInput, ExplanationGraphSummary
from anthill.contracts.findings import VerificationFinding
from anthill.contracts.goals import (
    AssessmentRecord,
    GoalAssessment,
    VerificationAssignment,
    VerificationGoal,
    VerificationGoalProposal,
)
from anthill.contracts.network import READ_CLI
from anthill.contracts.observations import ObservationRecord
from anthill.contracts.paths import PathGoal, PathResult
from anthill.contracts.scopes import InvestigationScope, InvestigationTarget, ScopeExpansionRequest
from anthill.contracts.scoping import (
    RelationApplicability,
    ScopingGoal,
    ScopingResult,
    result_candidates,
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
    ScopingProposal,
    VerifyFormalAction,
    VerifyOpenAction,
)
from anthill.diagnosis.hypothesis_verification.tool import (
    VerificationCall,
)
from anthill.diagnosis.scoping.agent import ModelScopingAgent
from anthill.evidence.interpreter import ObservationInterpreter
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.evidence.observations import InMemoryObservationStore
from anthill.knowledge.skills import DEFAULT_SKILL_REGISTRY, SkillRegistry, SkillSessionState
from anthill.network.capabilities import (
    CapabilityRegistry,
)
from anthill.network.context import NetworkContextView
from anthill.network.gateway import GatekeepingReadGateway
from anthill.network.path_reconstruction import reconstruct_path
from anthill.network.relation_projection import RelationProjection, project_relations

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
    if session.store is not None:
        with session.store.transaction(write=False) as tx:
            session.committed_observations = list(tx.observations(session.case.case_id))
            session.scoping_history.extend(tx.scoping_results(session.case.case_id))
        if session.scoping_history:
            session.scoping_result = session.scoping_history[-1]
    progress = ProgressAndStallTracker(session, lambda: pack())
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


    def current_direct_assessment(ref: str) -> bool:
        binding = session.delivered_direct_assessments.get(ref)
        if binding is None or (completed := session.completed_assessments.get(binding[0])) is None:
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
        for assessment_ref, (goal_id, question_id) in session.delivered_direct_assessments.items():
            if question.question_id != question_id:
                continue
            assignment = session.completed_assessments[goal_id][1]
            if question.question.strip() != assignment.goal.question.strip():
                continue
            report = session.completed_reports[goal_id]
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
            return session.access is not None and bool(session.access.delivered_answer_receipts(ref))
        if ref.startswith("span:"):
            if session.access is None or not session.access.delivered_span(ref, substantive=True):
                return False
            return not verify_span or session.access.assessment_span_source(ref) is not None
        row = session.ledger.get(ref)
        if row is None or ref not in session.active_evidence_ids():
            return False
        if any(
            expected is not None and getattr(row.version, key) != expected
            for key, expected in session.epochs.model_dump().items()
        ):
            return False
        return any(
            source.observation_id == row.observation_id
            and source.status is ObservationStatus.SUCCEEDED and not source.truncated
            and session.permits_relation_source(source)
            for source in session.committed_observations
        )

    def structural_projection(
        findings: Sequence[tuple[AtomicClaim, VerificationFinding]],
        staged: ScopingResult | None = None,
        *, permitted: Callable[[ObservationRecord], bool] | None = None,
        role_access: EvidenceAccess | None = None,
    ) -> RelationProjection:
        inventories = ()
        if session.store is not None:
            with session.store.transaction(write=False) as tx:
                inventories = tx.inventories(session.case.case_id)
        results = (*session.scoping_history, staged) if staged is not None else tuple(session.scoping_history)
        span_refs = {
            ref for result in results for _, candidate in result_candidates(result)
            for ref in candidate.span_refs
        }
        span_access = session.access if permitted is None else role_access
        spans = tuple(
            span for ref in sorted(span_refs)
            if span_access is not None and (span := span_access.visible_span(ref)) is not None
        )
        return project_relations(
            view=session.network_context, results=results,
            observations=session.committed_observations, spans=spans, ledger=session.ledger, epochs=session.epochs,
            capabilities=session.capabilities, inventories=inventories, permits=permitted or session.permits_relation_source,
            invalidations=session.ledger.invalidations, findings=findings,
        )


    def read_relation_projection() -> RelationProjection:
        session.refresh_projection_evidence()
        return structural_projection(session.current_pairs())

    def query_path(
        requested: PathGoal | None, *, goal: PathGoal | None, seconds: float,
    ) -> PathResult:
        if goal is not None and requested is not None and requested != goal:
            raise ContractViolation("PATH_GOAL_OUTSIDE_DELEGATION")
        selected = goal or requested
        if selected is None:
            selected = next(
                (result.goal.path_goal for result in reversed(session.scoping_history)
                 if result.goal.path_goal is not None), None,
            )
        if selected is None:
            raise ContractViolation("PATH_GOAL_REQUIRED")
        deadline = monotonic() + max(0, seconds)
        projection = read_relation_projection()
        return reconstruct_path(
            selected, projection, current_path_evidence, deadline=deadline,
        ).model_copy(update={"case_revision": session.case.revision})

    def current_path_evidence(ref: str) -> EvidenceRecord | None:
        record = session.ledger.get(ref)
        return record if record is not None and not session.ledger.invalidations(ref) else None

    session.access = session.local_access(
        f"diagnosis.general:{uuid4().hex}", session.read_seconds, carry_delivered_text=True,
        relations=read_relation_projection, query_path=query_path,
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
        sources = list(session.completed_assessments.values())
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
        else:
            # Include explicitly declared competitors for the visible GDA hypotheses.
            # HVA remains scoped to its delegated hypotheses.
            selected_refs = set(hypothesis_refs)
            hypothesis_refs.update(
                other
                for ref, row in hypotheses.items()
                for rival in row.alternative_to
                for other in ((rival,) if ref in selected_refs else
                              (ref,) if rival in selected_refs else ())
                if other in hypotheses
            )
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
                    for h, revision in session.hypothesis_bindings.get(outcome.assignment_ref, ())
                ),
            })
        cited = {ref for row in selected.values() for ref in (
            *row.proposal.evidence_refs, *row.proposal.finding_refs, *row.proposal.span_refs,
            *row.grounding_span_refs,
        )} | {ref for row in selected_hypotheses for ref in (
            *row["evidence_refs"], *row["span_refs"],
            *(ref for binding in (*row["supports"], *row["conflicts"]) for ref in binding["basis_ids"]),
        )}
        cited.update(
            basis for ref, row in findings.items() if ref in cited for basis in row.finding.evidence_refs
        )
        return build_explanation_graph(
            case_id=session.case.case_id, revision=session.case.revision,
            evidence_version=evidence_version(session.epochs, session.ledger.active_for_case(session.case.case_id)),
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
        records, _ = assessment_records(session.completed_assessments.values())
        graph = reasoning_graph(context)
        eligible = {node.id for node in graph.nodes if node.kind == "assessment_record"}
        # Explicit lookups may have selected a different bounded neighborhood.
        for ref in session.delivered_claims - eligible:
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


    def current_epistemic() -> EpistemicStateSummary:
        applicable_findings = frozenset(
            finding.finding_id for _, finding in session.current_pairs()
            if finding.assertion_truth in {TruthValue.TRUE, TruthValue.FALSE}
        )
        session.epistemic.refresh_question_answers(
            lambda ref: question_basis_is_current(ref, applicable_findings),
        )
        summary = session.epistemic.summary()
        valid_evidence = {
            item.evidence_id for item in session.ledger.active_for_case(session.case.case_id)
            if not any(expected and observed and expected != observed for expected, observed in (
                (session.epochs.config_epoch, item.version.config_epoch),
                (session.epochs.state_epoch, item.version.state_epoch),
            ))
        }
        valid_findings = {finding.finding_id for _, finding in session.current_pairs()
                          if set(finding.evidence_refs) <= valid_evidence}
        current_claims, _ = assessment_records(session.completed_assessments.values())
        return summary.model_copy(update={"hypotheses": tuple(
            project_hypothesis_basis(row, lambda ref: (
                ref in current_claims or ref in valid_findings or ref in valid_evidence or (
                    ref.startswith("span:") and session.access is not None
                    and session.access.assessment_span_source(ref) is not None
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
        session.refresh_projection_evidence()
        pairs = session.current_pairs()
        active_ids = session.active_evidence_ids()
        state = current_epistemic()
        declared_evidence = tuple(
            ref for row in state.hypotheses for ref in row.evidence_refs if ref in active_ids
        )
        finding_evidence = tuple(
            ref for ref in _approved_turn_detail_evidence_ids(state, pairs) if ref in active_ids
        )
        scoping_evidence = (*goal.evidence_refs, *evidence_refs) if goal else (
            session.scoping_result.evidence_refs if session.scoping_result else ()
        )
        if goal is None and session.scoping_result is not None:
            relation_refs = (
                *(row.relation_id for row in session.scoping_result.relations),
                *(ref for ref, _ in result_candidates(session.scoping_result)),
            )
        if goal is not None:
            relation_refs = (*relation_refs, *goal.relation_refs)
        goal_hints = tuple(dict.fromkeys((
            *(value for obj in goal.known_objects for value in obj.identity.values()),
            *goal.boundary_devices,
        ))) if goal else ()
        projection = structural_projection(pairs)
        state_skills = skills or session.skill_state
        state_skills.protocol_domains = frozenset(session.scope.protocol_domains)
        state_skills.update_active_hypotheses(
            goal.hypothesis_refs if goal else session.known_hypotheses,
        )
        skill_catalog, omitted_skills = state_skills.catalog()
        knowledge_slices, omitted_knowledge_slices = state_skills.slices()
        projection_access = role_access if goal else session.access
        focus = ContextPackFocus(
            object_hints=goal_hints,
            evidence_max_items=24 if goal is None else None,
            relation_refs=relation_refs,
            observation_refs=goal.observation_refs if goal else (
                session.scoping_result.observation_refs if session.scoping_result else ()
            ),
            evidence_detail_ids=tuple(dict.fromkeys((
                *(ref for ref in scoping_evidence if ref in active_ids),
                *declared_evidence, *finding_evidence,
            ))),
        )
        feedback = session.read_feedback
        if feedback is not None and projection_access is not None:
            feedback = feedback.model_copy(update={
                "archived_stdout": projection_access.archived_stdout_hint(feedback.observation_id),
            })
        result = build_context_pack(
            case=session.case,
            scope=session.scope,
            context=session.case_context,
            network_view=session.network_context,
            ledger=session.ledger,
            capabilities=session.capabilities,
            budget=session.budget,
            budget_stage="VERIFICATION",
            epochs=session.epochs,
            findings=pairs,
            read_feedback=feedback,
            observations=session.committed_observations,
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
                session.discovery if session.discovery is not None and session.discovery.scope == session.scope
                and session.discovery.context == session.case_context and session.discovery.network_view == session.network_context
                else None
            ),
            hypotheses={
                row.ref: (*row.evidence_refs, *(ref for binding in (*row.supports, *row.conflicts)
                                               for ref in binding.basis_ids))
                for row in state.hypotheses
            },
            focus=focus,
        )
        recent_paths = tuple(
            row for row in reversed(session.scoping_history) if row.goal.path_goal is not None
        )[:3]
        path = None
        if goal is None and recent_paths:
            previous = recent_paths[0]
            assert previous.goal.path_goal is not None
            path = reconstruct_path(previous.goal.path_goal, projection, current_path_evidence)
            path = path.model_copy(update={
                "case_revision": session.case.revision, "delegation_id": previous.delegation_id,
            })
        focused_devices = set(session.scope.observation_targets)
        visible_devices = sorted(
            session.inventory.devices, key=lambda name: (name not in focused_devices, name),
        )[:focus.max_items]
        per_device_platform = getattr(probe_gw, "_device_platforms", {})
        return result.model_copy(
            update={
                "question": session.case.task.question,
                "inventory_devices": tuple(visible_devices),
                "omitted_inventory_devices": len(session.inventory.devices) - len(visible_devices),
                "device_platforms": {
                    name: per_device_platform[name] for name in visible_devices
                    if session.case.task.can_read(name) and name in per_device_platform
                },
                "device_capabilities": {
                    name: {op: status.value for op, status in ops.items()
                           if op in session.case.task.allowed_operations - session.case.task.denied_operations}
                    for name, ops in session.inventory.device_capabilities.items()
                    if name in visible_devices and session.case.task.can_read(name)
                },
                "capability_probe_issues": {
                    name: capability_probe_issues[name] for name in visible_devices
                    if session.case.task.can_read(name) and name in capability_probe_issues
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
                    session.latest_question_result.model_copy(update={"requires_disposition": False})
                    if session.latest_question_result is not None
                    and session.latest_question_result.link.action_ref in session.acknowledged_question_results
                    else session.latest_question_result
                ) if goal is None else None,
                "authorized_investigation": {
                    "readable_devices": sorted(session.case.task.readable_devices - session.case.task.denied_read_devices),
                    "fault_attribution_exclusions": sorted(session.case.task.excluded_fault_targets),
                    "comparison_only_devices": sorted(
                        (session.case.task.readable_devices - session.case.task.denied_read_devices)
                        & session.case.task.excluded_fault_targets
                    ),
                    "scope_observation_targets": sorted(session.scope.observation_targets),
                    "scope_fault_search_targets": sorted(session.scope.fault_search_targets),
                    "allowed_operations": sorted(session.case.task.allowed_operations - session.case.task.denied_operations),
                } if goal is None else {},
                "path_result": path,
                "prior_path_goals": tuple(
                    row.goal.path_goal for row in recent_paths if row.goal.path_goal is not None
                ),
                "scoping_result": (
                    session.scoping_result.model_copy(update={
                        "relations": tuple(
                            row.relation for row in result.network_context.relevant_relations
                            if row.relation.relation_id in relation_refs
                            and row.applicability is RelationApplicability.CURRENT
                        ),
                        # Objects are bounded by the committed Scoping snapshot, not
                        # reconstructed from the separately filtered relation view.
                        "discovered_objects": session.scoping_result.discovered_objects[:32],
                        "omitted_discovered_objects": (
                            session.scoping_result.omitted_discovered_objects
                            + max(0, len(session.scoping_result.discovered_objects) - 32)
                        ),
                        "limitations": tuple(dict.fromkeys((
                            *session.scoping_result.limitations,
                            "SCOPING_HANDOFF_SOURCE: discovered objects are Scoping snapshot leads; "
                            "references are indexes, not proof of raw content delivered to diagnosis.",
                        ))),
                        "candidates": (),
                        "observation_refs": tuple(
                            row.observation_id for row in result.observation_summary
                            if row.observation_id in session.scoping_result.observation_refs
                        ),
                        "evidence_refs": tuple(
                            row.evidence_id for row in result.evidence_summary
                            if row.evidence_id in session.scoping_result.evidence_refs and row.active
                            and row.epoch_match is EpochMatch.MATCH
                        ),
                        "path_result": None,
                        "span_refs": tuple(
                            ref for ref in session.scoping_result.span_refs
                            if any(row.span_id == ref for row in result.retained_spans)
                        ),
                    }) if goal is None and session.scoping_result else None
                ),
                "evidence_access_options": (
                    {"available": True, "raw_text_authorized": session.allow_model_raw_output,
                     "remaining": projection_access.remaining(),
                     "get_relation": True, "list_relations": True,
                     "reconstruct_path": True,
                     "get_reasoning_graph": goal is None} if projection_access else {}
                ),
            }
        )

    def decision_input(
        context: ContextPack,
        *,
        category: DiagnosisDecision = DiagnosisDecision.CONTINUE,
        state: EpistemicStateSummary | None = None,
        turn: DiagnosisTurn | None = None,
        claim_material: Mapping[str, tuple[str, ...]] | None = None,
    ) -> DiagnosisDecisionInput:
        state = state if state is not None else context.epistemic_state
        proposal = turn.decision_proposal if turn else None
        handled = {
            ref for row in proposal.contradictions
            for ref in (*row.evidence_refs, *row.finding_refs)
        } if proposal else set()
        active_evidence = {
            row.evidence_id for row in context.evidence_summary
            if row.active and row.epoch_match is EpochMatch.MATCH
        }
        if handled and claim_material:
            for ref, material in claim_material.items():
                sources = active_evidence.intersection(material)
                if sources and sources <= handled:
                    handled.add(ref)
        return build_decision_input(
            case_id=session.case.case_id,
            case_revision=session.case.revision,
            scope_revision=context.investigation_scope.revision,
            decision_category=category.value,
            evidence_version=evidence_version(session.epochs, session.ledger.active_for_case(session.case.case_id)),
            hypotheses=[row.model_dump(mode="json") for row in state.hypotheses],
            critical_unknowns=[row.model_dump(mode="json") for row in state.critical_unknowns],
            available_evidence=frozenset(active_evidence),
            budget_used={key.value: value for key, value in session.budget.used.items()},
            budget_limits={key.value: value for key, value in session.budget.limits.items()},
            constraints=tuple(sorted(session.case.task.excluded_fault_targets)),
            selected_refs=frozenset(proposal.selected_hypotheses if proposal else ()),
            grounded_anchor_refs=frozenset(row.hypothesis_ref for row in proposal.anchors)
            if proposal else frozenset(),
            handled_conflicts=frozenset(handled),
        )


    def scoping_snapshot(
        goal: PathGoal | None, path: PathResult | None = None,
    ) -> tuple[object, ...]:
        if goal is not None and path is None:
            path = query_path(None, goal=goal, seconds=session.read_seconds())
        path_material = path.model_dump_json(exclude={
            "case_revision", "delegation_id", "states_examined",
        }) if path else None
        return (
            session.case.task.revision, session.scope.revision, session.case_context.revision, session.network_context.revision,
            session.epochs.config_epoch, session.epochs.state_epoch,
            tuple(row.observation_id for row in session.committed_observations),
            session.active_evidence_ids(), tuple(span.span_id for span in session.access.spans()) if session.access else (),
            tuple(ref for result in session.scoping_history for ref, _ in result_candidates(result)),
            path_material,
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
            direct = direct_answer_basis(selected.get(ref), item.basis_refs)
            grounds: list[str] = [direct[0]] if direct else []
            covered = direct[1] if direct else set()
            for basis in item.basis_refs:
                if basis in covered:
                    continue
                if basis.startswith("obs:"):
                    ev_candidates = [
                        row.evidence_id for row in context.evidence_summary
                        if row.observation_id == basis and row.evidence_id in session.delivered_question_basis
                        and question_basis_is_current(row.evidence_id, terminal)
                    ]
                    span_candidates = [
                        span.span_id for span in session.access.spans()
                        if span.observation_id == basis and span.span_id in session.delivered_question_basis
                        and question_basis_is_current(span.span_id, terminal, verify_span=True)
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
                            and question_basis_is_current(source, terminal, verify_span=True)
                            for source in sources
                        ):
                            grounds.extend(sources)
                            continue
                if (
                    basis.startswith("assess:") or basis not in session.delivered_question_basis
                    or not question_basis_is_current(basis, terminal, verify_span=True)
                ):
                    valid_examples = [
                        *[
                            row.evidence_id for row in context.evidence_summary
                            if row.evidence_id in session.delivered_question_basis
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


    def review_turn(
        turn: DiagnosisProposal, revision: int, required_stop: str | None
    ) -> JsonValue | None:
        context = pack()
        if isinstance(turn.action, (ConcludeAction, VerifyOpenAction, VerifyFormalAction, DelegateScopingAction)):
            if session.model_snapshot is None:
                raise RuntimeError("Missing model input snapshot")
            current = decision_input(context)
            authoritative_revision = session.case.revision
            if session.store is not None:
                with session.store.transaction(write=False) as tx:
                    authoritative_revision = tx.get(session.case.case_id).revision
            for field, proposed, actual in (
                ("CASE_REVISION", session.model_snapshot[0], authoritative_revision),
                ("SCOPE_REVISION", session.model_snapshot[1], session.scope.revision),
                ("EVIDENCE_VERSION", session.model_snapshot[2], current.evidence_version),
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
        context = pack()
        if session.model_context is not None:
            turn = _bind_interpretation_evidence_refs(turn, context, session.model_context, session.access)
        previous_snapshots = {
            item.ref: item
            for item in (
                track.current for track in session.epistemic._hypotheses.values() if track.history
            )
        }
        try:
            claim_material = shared_claim_material(context)
            turn = _bind_hypothesis_updates(
                turn, previous_snapshots, context, session.general_basis & session.delivered_question_basis,
                claim_material=claim_material, delivered_claims=session.delivered_claims,
            )
            if isinstance(turn.action, (VerifyOpenAction, VerifyFormalAction)):
                action = turn.action
                assert session.model_context is not None
                proposal_context = session.model_context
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
                assert session.model_snapshot is not None
                turn = turn.model_copy(update={"decision_proposal": turn.action.to_decision_proposal(
                    case_revision=session.model_snapshot[0], scope_revision=session.model_snapshot[1],
                    evidence_version=session.model_snapshot[2],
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
            verdict = _span_reference_verdict(turn, context, session.access, session.model_context)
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
                    scoped_refs = structural_projection(session.current_pairs()).groups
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
                    previous_snapshot = session.previous_delegations.get(scoping_goal_key(goal))
                    if (
                        previous_snapshot is not None
                        and previous_snapshot == scoping_snapshot(goal.path_goal)
                    ):
                        raise ContractViolation("SCOPING_GOAL_ALREADY_INVESTIGATED")
                    payload["scoping_delegation_id"] = f"scoping:{session.case.case_id}:{session.case.revision + 1}"
                    payload["parent_action_id"] = f"diagnosis:{revision}"
                if proposal is not None:
                    current_input = decision_input(context)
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
                    ready = decision_input(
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
                    records, _ = assessment_records(session.completed_assessments.values())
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


    progress.known_context = progress.trusted_context(pack())


    async def delegate_scoping(proposal: ScopingProposal) -> None:
        pending, session.pending_scoping = session.pending_scoping, None
        if pending is None or pending[1] != session.case.revision or any(
            getattr(pending[0], field) != getattr(proposal, field)
            for field in ("objective", "known_objects", "structural_unknowns", "boundary_devices")
        ):
            raise ContractViolation("SCOPING_TURN_NOT_COMMITTED")
        goal = pending[0]
        link = session.question_action
        await run_scoping_pass(goal, parent_action_id=pending[2])
        if link is not None and link.action == "DELEGATE_SCOPING" and session.scoping_result is not None:
            related = QuestionInvestigationResult(
                link=link, outcome="EXECUTED", status=session.scoping_result.outcome,
                error_code=session.scoping_result.stop_reason,
                observation_refs=session.scoping_result.observation_refs,
                evidence_refs=session.scoping_result.evidence_refs, span_refs=session.scoping_result.span_refs,
                requires_disposition=True,
            )
            session.trace.append("diagnosis_scoping_feedback", {
                "delegation_id": session.scoping_result.delegation_id,
                "question_result": related.model_dump(mode="json"),
            })
            session.record_question_result(related)

    async def run_scoping_pass(
        goal: ScopingGoal, *, parent_action_id: str | None = None,
        limits: InitialScopingLimits | None = None,
    ) -> None:
        delegation_id = f"scoping:{session.case.case_id}:{session.case.revision}"
        deadline = monotonic() + (limits.seconds if limits else delegated_scoping_seconds)

        def seconds() -> float:
            return min(deadline - monotonic(), session.read_seconds())

        initial_budget = dict(session.budget.used)
        boundary_devices = {device.upper() for device in goal.boundary_devices}

        def scoping_availability(resource: BudgetResource) -> int:
            assert limits is not None
            available = session.budget.available(resource)
            reserve = min(ACCESS_LIMITS.get(resource, 0) // 4, available)
            used = session.budget.used.get(resource, 0) - initial_budget.get(resource, 0)
            local = {
                BudgetResource.EVIDENCE_ACCESS: limits.max_accesses,
                BudgetResource.MODEL_RAW_BYTES: limits.max_raw_bytes,
            }.get(resource, available)
            return max(0, min(available - reserve, local - used))

        child_access = session.local_access(
            f"{SCOPING_ROLE}:{delegation_id}", seconds, goal.path_goal,
            availability=scoping_availability if limits else None,
            relations=read_relation_projection, query_path=query_path,
        )
        initial_relations = {row.relation_id for row in session.network_context.relations}
        initial_spans = {row.span_id for row in child_access.spans()} if child_access else set()
        first_observation = len(session.committed_observations)
        child_hypotheses = set(goal.hypothesis_refs)
        child_skills = SkillSessionState(
            registry=session.skill_state.registry,
            platforms=frozenset(
                platform for name, platform in getattr(probe_gw, "_device_platforms", {}).items()
                if name in goal.boundary_devices
            ),
            protocol_domains=frozenset(session.scope.protocol_domains),
            capabilities=session.capabilities,
            allowed_operations=session.case.task.allowed_operations - session.case.task.denied_operations,
        )
        read_limitations: list[str] = []

        def audit(kind: str, details: dict[str, JsonValue]) -> None:
            session.trace.append(kind, {
                **details, "case_id": session.case.case_id, "case_revision": session.case.revision,
                "role": SCOPING_ROLE, "delegation_id": delegation_id,
                "parent_action_id": parent_action_id,
                "task_revision": session.case.task.revision, "scope_revision": session.scope.revision,
            })

        def child_pack(*, take_skill_feedback: bool = False) -> ContextPack:
            observed = {row.observation_id for row in session.committed_observations[first_observation:]}
            context = pack(
                goal, relation_refs=tuple(
                    row.relation_id for row in session.network_context.relations
                    if row.relation_id not in initial_relations
                ),
                evidence_refs=tuple(
                    row.evidence_id for row in session.ledger.active_for_case(session.case.case_id)
                    if row.observation_id in observed
                ),
                skills=child_skills, role_access=child_access,
                take_skill_feedback=take_skill_feedback,
            )
            state = context.epistemic_state
            allowed = session.case.task.allowed_operations - session.case.task.denied_operations
            executable = {
                device: sorted(
                    operation for operation in allowed & (session.capabilities.operations | {READ_CLI})
                    if session.inventory.device_capabilities.get(device, {}).get(operation)
                    is not DeviceCapabilityApplicability.UNSUPPORTED
                )
                for device in sorted(boundary_devices & session.inventory.devices) if session.case.task.can_read(device)
            }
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
                "available_capabilities": tuple(
                    row for row in context.available_capabilities
                    if any(row.operation in operations for operations in executable.values())
                ),
                "authorized_investigation": {
                    "network_read_operations_by_device": executable,
                    "allowed_config_sections": sorted(session.case.task.allowed_config_sections),
                    "denied_config_sections": sorted(session.case.task.denied_config_sections),
                },
            })

        async def child_read(
            read: DiagnosisReadProposal | CliReadProposal, allow_new_read: bool,
        ) -> tuple[bool, JsonValue | None] | tuple[bool, JsonValue | None, str]:
            context = child_pack()
            evidence_refs = read.evidence_refs if isinstance(read, DiagnosisReadProposal) else ()
            try:
                if isinstance(read, DiagnosisReadProposal):
                    if read.operation == READ_CLI:
                        raise ContractViolation("USE_READ_CLI_FOR_COMMAND")
                    admitted = read_coordinator.prepare_read(
                        read, context, child_hypotheses, seconds(), role=SCOPING_ROLE,
                        task_ref=delegation_id,
                    )
                else:
                    admitted = read_coordinator.prepare_cli_read(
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
            if not allow_new_read and admitted.reused_from is None:
                return False, {"stage": "HOST_ADMISSION", "code": "SCOPING_NETWORK_READ_LIMIT",
                               "reason": "SCOPING_NETWORK_READ_LIMIT"}
            successor = session.case.advance(CaseStatus.RUNNING)

            def reserve(tx: DomainTransaction) -> None:
                tx.replace(successor, session.case.revision)
                session.require_current_read_context(tx, evidence_refs)
                if admitted.reused_from is None:
                    session.budget.reserve(admitted.lease, {BudgetResource.NETWORK_READ: 1})
                session.persist_budget(tx)

            if session.store is None and admitted.reused_from is None:
                session.budget.reserve(admitted.lease, {BudgetResource.NETWORK_READ: 1})
            session.trace.append("scoping_read_admitted", {
                "request": admitted.request.model_dump(mode="json"),
                "purpose": read.purpose, "evidence_refs": list(evidence_refs),
                "hypothesis_refs": list(read.hypothesis_refs), "case_revision": successor.revision,
                "delegation_id": delegation_id, "parent_action_id": parent_action_id,
                "role": SCOPING_ROLE,
            }, commit=reserve)
            session.case = successor
            previously_known = progress.trusted_context(context)
            fresh_raw = await read_coordinator.commit_read(admitted, SCOPING_ROLE, seconds())
            if session.archive_failed:
                return False, {
                    "stage": "HOST_ADMISSION",
                    "code": "RAW_OUTPUT_ARCHIVE_FAILED",
                    "reason": "RAW_OUTPUT_ARCHIVE_FAILED",
                }
            assert session.read_feedback is not None
            observation = next(
                (
                    row for row in reversed(session.committed_observations)
                    if row.observation_id == session.read_feedback.observation_id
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
            return (fresh_raw or bool(progress.trusted_context(child_pack()) - previously_known), None,
                    observation.observation_id)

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

        audit("scoping_started", {"network_revision": session.network_context.revision})
        returned, stop_reason, calls = await investigate_structure(
            agent=ModelScopingAgent(model), delegation_id=delegation_id, goal=goal,
            pack=lambda: child_pack(take_skill_feedback=True), read=child_read,
            load_skill=child_load, access=child_access, budget=session.budget, limits=limits,
            active_evidence_ids=session.active_evidence_ids, remaining_calls=model_calls_remaining,
            seconds=seconds, audit=audit,
        )
        rows = session.committed_observations[first_observation:]
        observation_ids = {row.observation_id for row in rows}
        new_evidence = tuple(
            row.evidence_id for row in session.ledger.active_for_case(session.case.case_id)
            if row.observation_id in observation_ids
        )
        new_spans = tuple(
            row.span_id for row in child_access.spans() if row.span_id not in initial_spans
        ) if child_access else ()
        selected = set(returned.relation_refs if returned else ())
        new_relations = tuple(
            row for row in session.network_context.relations if row.relation_id not in initial_relations
        )
        used = {
            resource.value: count - initial_budget.get(resource, 0)
            for resource, count in session.budget.used.items() if count > initial_budget.get(resource, 0)
        }
        remaining = model_calls_remaining()
        successor = session.case.advance(CaseStatus.RUNNING)
        result = build_scoping_result(
            delegation_id=delegation_id, goal=goal, returned=returned, stop_reason=stop_reason,
            model_calls=calls, case_revision=successor.revision, scope_revision=session.scope.revision,
            network_revision=session.network_context.revision, new_relations=new_relations,
            selected_relations=tuple(
                row for row in session.network_context.relations if row.relation_id in selected
            ),
            observation_operations={row.observation_id: row.operation for row in rows},
            active_evidence_ids=session.active_evidence_ids(), new_evidence=new_evidence,
            new_spans=new_spans, budget_used=used, allow_raw=session.allow_model_raw_output,
            local_access_available=child_access is not None,
            usable_observation_refs=frozenset(
                row.observation_id for row in session.committed_observations
                if row.status is ObservationStatus.SUCCEEDED and not row.truncated
                and row.payload.get("config_epoch") == session.epochs.config_epoch
                and row.payload.get("state_epoch") == session.epochs.state_epoch
                and (row.operation != READ_CLI or _complete_stdout_digest(row) is not None)
                and row.normalization_status != "FAILED"
                and row.device in boundary_devices and session.permits_relation_source(row)
            ),
            read_limitations=tuple(read_limitations),
        )

        path_result = None
        if goal.path_goal is not None:
            session.refresh_projection_evidence()
            deadline_at = monotonic() + max(0, seconds())
            path_result = reconstruct_path(
                goal.path_goal, structural_projection(session.current_pairs(), staged=result),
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
                    returned.unresolved if returned and returned.unresolved
                    else () if outcome == "ANSWERED"
                    else result.unresolved or goal.structural_unknowns
                ),
            })

        cited_evidence = tuple(dict.fromkeys((
            *(returned.evidence_refs if returned else ()),
            *(ref for _, candidate in result_candidates(result) for ref in candidate.evidence_refs),
        )))
        cited_spans = {
            *(returned.span_refs if returned else ()),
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
            tx.replace(successor, session.case.revision)
            session.require_current_read_context(tx, (*cited_evidence, *path_evidence))
            if any(tx.span(session.case.case_id, ref) is None for ref in cited_spans):
                raise ContractViolation("SCOPING_SPAN_CONTEXT_CHANGED")
            session.persist_budget(tx)
            if tx.network_view(session.case.case_id).revision != session.network_context.revision:
                raise ContractViolation("SCOPING_NETWORK_CONTEXT_CHANGED")

        session.trace.append("scoping_result", {
            **result.model_dump(mode="json"),
            "parent_action_id": parent_action_id, "role": SCOPING_ROLE,
            "remaining_llm_calls": remaining, "task_revision": session.case.task.revision,
            "epochs": session.epochs.model_dump(mode="json"),
        }, commit=persist_result)
        session.case, session.scoping_result = successor, result
        session.scoping_history.append(result)
        session.previous_delegations[scoping_goal_key(goal)] = scoping_snapshot(goal.path_goal, path_result)
        if limits is not None:
            return
        progress.record_progress(
            outcome=f"SCOPING_{result.outcome}",
            new_material=bool(new_spans or new_evidence or new_relations or any(
                candidate.revises for _, candidate in result_candidates(result)
            )),
        )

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
        if session.general_scoping is not None and session.general_scoping.delegation_id != session.delivered_scoping_id:
            session.trace.append("scoping_diagnosis_context", {
                "delegation_id": session.general_scoping.delegation_id,
                "case_revision": session.case.revision,
                "diagnosis_revision": int(invocation.removeprefix("diagnosis:")),
                "network_revision": session.network_context.revision,
                "invocation": invocation,
                "relation_refs": [row.relation_id for row in session.general_scoping.relations],
                "candidate_refs": list(session.general_scoping_candidates),
                "observation_refs": list(session.general_scoping.observation_refs),
                "evidence_refs": list(session.general_scoping.evidence_refs),
                "span_refs": list(session.general_scoping.span_refs),
            })
            session.delivered_scoping_id = session.general_scoping.delegation_id
        if session.access is not None:
            session.access.delivered(feedback, invocation)
            for state in handoff_states:
                session.access.deliver_detached(state, invocation)
            handoff_states.clear()
        if session.general_knowledge:
            session.trace.append("diagnosis_knowledge_delivered", {
                "invocation": invocation, "knowledge_refs": list(session.general_knowledge),
            })
        if session.general_questions:
            session.trace.append("diagnosis_question_context_delivered", {
                "invocation": invocation, "questions": session.general_questions,
            })
        if session.general_question_result is not None:
            session.delivered_question_results.add(session.general_question_result.link.action_ref)
            if (session.general_question_result.requires_disposition
                    and session.general_question_result.link.action_ref not in session.acknowledged_question_results):
                session.pending_question_results[session.general_question_result.link.question_ref] = (
                    session.general_question_result
                )
            if (
                session.general_question_result.link.action == "VERIFY" and session.question_report is not None
                and session.question_report.agent_assessment is not None
                and session.question_report.agent_assessment.status in {"SUPPORTED", "REFUTED"}
            ):
                refs = set(session.question_report.agent_assessment.basis_assessment_refs)
                for row in session.question_report.accepted_assessments:
                    if row.direct_goal_answer and row.assessment_id in refs:
                        session.delivered_direct_assessments[row.assessment_id] = (
                            session.question_report.goal_id, session.general_question_result.link.question_id,
                        )
            session.trace.append("diagnosis_question_result_delivered", {
                "invocation": invocation,
                "question_result": session.general_question_result.model_dump(mode="json"),
            })
        if session.access is not None and session.model_context is not None:
            session.general_basis.update(
                row.evidence_id for row in session.model_context.evidence_summary
                if row.active and row.epoch_match is not EpochMatch.MISMATCH
                and row.fact.get("kind") == "raw_cli"
                and session.access.delivered_answer_receipts(row.observation_id)
            )
        if session.model_context is not None and session.model_context.reasoning_graph is not None:
            session.delivered_claims.update(
                node.id for node in session.model_context.reasoning_graph.nodes if node.kind == "assessment_record"
            )
        session.delivered_question_basis.update(session.general_basis)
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
        if feedback is not None or session.scoping_result is None:
            return windows
        context = pack()
        applicable = {
            row.observation_id for row in context.evidence_summary
            if row.active and row.epoch_match is EpochMatch.MATCH
            and row.fact.get("kind") == "raw_cli"
            and row.evidence_id in session.scoping_result.evidence_refs
            and row.observation_id in session.scoping_result.observation_refs
        }
        for observation_id in session.scoping_result.observation_refs:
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


    def model_input(context: ContextPack) -> JsonValue:
        session.model_context = context
        session.general_scoping = context.scoping_result
        candidate_ids = {ref for ref, _ in result_candidates(session.scoping_result)} if session.scoping_result else set()
        session.general_scoping_candidates = tuple(
            source.record_ref for group in context.network_context.relation_groups for source in group.sources
            if source.record_ref in candidate_ids and source.applicability is RelationApplicability.CURRENT
            and source.candidate is not None
        )
        session.general_question_result = context.question_result
        session.general_basis = {
            row.evidence_id for row in context.evidence_summary
            if row.active and row.epoch_match is not EpochMatch.MISMATCH
            and (row.fact.get("kind") != "raw_cli" or (
                session.access and session.access.delivered_answer_receipts(row.observation_id)
            ))
        } | {
            row.finding.finding_id for row in context.finding_summary
        } | {
            row.span_id for row in context.retained_spans
            if session.access is not None and session.access.delivered_span(row.span_id, substantive=True)
        }
        session.general_questions = [
            {"question_id": row.question_id, "ref": row.ref, "disposition": row.disposition}
            for row in context.epistemic_state.critical_unknowns
        ]
        session.general_knowledge = tuple(
            session.skill_state.canonical_ref(item) for item in context.knowledge_slices
        )
        if context.path_result is not None:
            path = context.path_result
            session.trace.append("diagnosis_path_context", {
                "delegation_id": path.delegation_id, "case_revision": session.case.revision,
                "completeness": path.completeness,
                "relation_refs": list(dict.fromkeys(
                    ref for chain in path.paths for hop in chain.hops for ref in hop.record_refs
                )),
                "gaps": [gap.reason for gap in path.gaps],
            })
        if context.read_feedback is not None:
            session.trace.append("diagnosis_read_context", {
                "case_revision": session.case.revision,
                "observation_id": context.read_feedback.observation_id,
                "visible_evidence_refs": [
                    row.evidence_id for row in context.evidence_summary
                    if row.observation_id == context.read_feedback.observation_id
                ],
            })
        decision = decision_input(context).model_dump(mode="json")
        session.model_snapshot = (session.case.revision, context.investigation_scope.revision, str(decision["evidence_version"]))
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
            } for ref, pending in session.pending_question_results.items()],

            "last_targeted_question": next((
                row.question for row in questions
                if latest is not None and row.question_id == latest.link.question_id
            ), None),
            "established_answers": [
                {"question_ref": row.ref, "question": row.question, "answer": row.answer,
                 "basis_refs": list(row.answer_basis_refs)}
                for row in sorted(questions, key=lambda item: item.last_revision, reverse=True)
                if row.disposition == "ANSWERED"
            ][:4],
            "open_question_refs": [row.ref for row in questions if row.disposition == "OPEN"][:8],
            "applicable_direct_report_answers": [
                {"basis_ref": row.assessment_id, "question_ref": latest.link.question_ref,
                 "explanation": row.proposal.explanation, "limitations": list(row.proposal.limitations)}
                for row in session.question_report.accepted_assessments
                if row.direct_goal_answer and row.assessment_id in latest.assessment_refs
                and row.assessment_id in session.question_report.agent_assessment.basis_assessment_refs
            ] if (
                latest is not None and session.question_report is not None
                and session.question_report.agent_assessment is not None
                and session.question_report.agent_assessment.status in {"SUPPORTED", "REFUTED"}
            ) else [],
        }
        current_stalls = [
            record for (scope_key, _), record in progress.stalled_actions.items()
            if scope_key == progress.stall_scope()
        ]
        if current_stalls:
            decision["stalled_investigations"] = {
                "actions": list[JsonValue](current_stalls[-8:]),
                "devices": list(progress.stalled_devices),
                "alternative_targets": list[JsonValue](progress.stall_alternatives()),
                "next_step": progress.stall_guidance(),
            }
        allowed_reads = sorted(
            session.case.task.allowed_operations & session.capabilities.operations - session.case.task.denied_operations
        )
        read_unavailable = (
            "GDA_READS_AWAIT_FIRST_HANDOFF" if gda_read_gate_blocked(session.epistemic.summary().hypotheses) else
            "RAW_OUTPUT_ARCHIVE_FAILED" if session.archive_failed else
            "NETWORK_READ_BUDGET_EXHAUSTED" if session.budget.available(BudgetResource.NETWORK_READ) == 0 else
            "NO_AUTHORIZED_READ_OPERATION" if not allowed_reads else None
        )
        verification_devices = sorted(
            set(context.investigation_scope.observation_targets) & session.case.task.readable_devices
            - session.case.task.denied_read_devices
        )
        decision["action_availability"] = {
            "VERIFY_OPEN": {
                "available": bool(verification_devices and not session.archive_failed
                                  and session.budget.available(BudgetResource.LLM_CALL) > 1),
                "target_devices": verification_devices,
            },
            "authorized_network_operations": allowed_reads if read_unavailable is None else [],
            "network_read_unavailable_reason": read_unavailable,
            "remaining_network_reads": session.budget.available(BudgetResource.NETWORK_READ),
            "remaining_formal_verification_steps": session.budget.available(BudgetResource.VERIFY_STEP),
        }
        return decision

    async def initialize_scoping() -> None:
        if initial_scoping is None:
            return
        devices = tuple(sorted(d for d in session.scope.observation_targets if session.case.task.can_read(d)))[:12]
        if not devices or session.archive_failed:
            session.trace.append("initial_scoping_skipped", {
                "reason": "RAW_OUTPUT_ARCHIVE_FAILED" if session.archive_failed else "NO_SAFE_READ_SCOPE",
                "scope_revision": session.scope.revision,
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
        allowed = session.case.task.allowed_operations - session.case.task.denied_operations
        readable_operations = allowed & (session.capabilities.operations | {READ_CLI})
        can_read = (
            initial_scoping.max_reads > 0
            and session.budget.available(BudgetResource.NETWORK_READ) > INITIAL_DIAGNOSIS_READ_RESERVE
            and any(
                session.inventory.device_capabilities.get(device, {}).get(operation)
                is not DeviceCapabilityApplicability.UNSUPPORTED
                for device in devices for operation in readable_operations
            )
        )
        if not can_read:
            context = pack(goal)
            reusable = (
                any(row.active and row.epoch_match is EpochMatch.MATCH for row in context.evidence_summary)
                or any(row.status is ObservationStatus.SUCCEEDED and row.epochs == session.epochs
                       and not row.truncated for row in context.observation_summary)
                or bool(context.network_context.relevant_relations)
            )
            if not reusable:
                session.trace.append("initial_scoping_skipped", {
                    "reason": "NO_SAFE_READ_SCOPE", "scope_revision": session.scope.revision,
                })
                return
        await run_scoping_pass(goal, limits=initial_scoping)

    try:
        if session.access is not None:
            session.access.reasoning_graph = lambda refs: reasoning_graph(pack(), refs=refs)
        await initialize_scoping()
        verification = VerificationRunner(
            session, progress, read_coordinator, model, assemble, probe_gw, max_rounds,
            installed_verification_operations, verification_operations,
            pack, current_epistemic, structural_projection, reasoning_graph, load_skill,
        )


        stop = await GeneralDiagnosisAgent(model).run(
            context_pack=lambda: (context := pack()).model_copy(update={
                "reasoning_graph": reasoning_graph(context) if session.completed_assessments else None,
            }),
            verify_hypothesis=verification.execute_verification,
            verification_operations=verification_operations,
            revise_scope=review_scope,
            read_network=read_coordinator.execute_read,
            read_cli=read_coordinator.execute_cli_read,
            load_skill=execute_load_skill,
            inspect_evidence=inspect_evidence,
            delegate_scoping=delegate_scoping,
            evidence_input=session.access.take_feedback if session.access else lambda: None,
            evidence_delivered=note_general_delivery,
            carry_evidence=carry_general_evidence,
            review_turn=review_turn,
            required_stop=progress.required_stop,
            committed_hypothesis_refs=lambda: sorted(session.known_hypotheses),
            delivered_hypothesis_findings=lambda: session.delivered_question_basis,
            record_correction=record_correction,
            decision_input=model_input,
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
        pack=pack,
        current_epistemic=current_epistemic,
        decision_input=decision_input,
        current_pairs=session.current_pairs,
    )
