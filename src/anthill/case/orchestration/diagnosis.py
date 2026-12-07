"""Case-side authority and persistence for the diagnosis supervisor's tools."""

from collections.abc import Callable
from sqlite3 import Error as SQLiteError
from uuid import uuid4

from anthill.case.assembly import AssembleDelegation
from anthill.case.budget import BudgetLedger
from anthill.case.diagnosis_trace import DiagnosisTrace
from anthill.case.inventory import AttestedInventory
from anthill.case.orchestration.action_executor import DiagnosisActionExecutor
from anthill.case.orchestration.context_projector import (
    DiagnosisContextProjector,
    ScopingContext,
)
from anthill.case.orchestration.context_projector import (
    _approved_turn_detail_evidence_ids as _approved_turn_detail_evidence_ids,
)
from anthill.case.orchestration.dynamic_scoping import (
    ScopingLimits,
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
from anthill.case.orchestration.session import (
    DiagnosisSession,
)
from anthill.case.orchestration.session import (
    _active_hypothesis_refs as _active_hypothesis_refs,
)
from anthill.case.orchestration.session import (
    _has_completed_verification_handoff as _has_completed_verification_handoff,
)
from anthill.case.orchestration.session import (
    _has_relevant_assessment as _has_relevant_assessment,
)
from anthill.case.orchestration.turn_admission import (
    TurnAdmissionService,
)
from anthill.case.orchestration.turn_admission import (
    _bind_hypothesis_updates as _bind_hypothesis_updates,
)
from anthill.case.orchestration.turn_admission import (
    _bind_interpretation_evidence_refs as _bind_interpretation_evidence_refs,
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
from anthill.case.orchestration.verification_host import VerificationHost
from anthill.case.orchestration.verification_runner import (
    VERIFICATION_OPERATIONS as VERIFICATION_OPERATIONS,
)
from anthill.case.orchestration.verification_runner import (
    VerificationRunner,
    _bind_delivered_route_input,
)
from anthill.case.sqlite_store import DomainTransaction
from anthill.contracts.case import CaseRecord
from anthill.contracts.commands import CaseRunResult
from anthill.contracts.context import CaseContext
from anthill.contracts.context_pack import (
    ContextEpochs,
    ContextPack,
)
from anthill.contracts.diagnosis import (
    DiagnosisResult,
)
from anthill.contracts.errors import (
    ContractViolation,
)
from anthill.contracts.scopes import InvestigationScope
from anthill.diagnosis.agents.structured import StructuredModel
from anthill.diagnosis.general_diagnosis.supervisor import (
    DiagnosisStop,
    GeneralDiagnosisAgent,
)
from anthill.evidence.interpreter import ObservationInterpreter
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.evidence.observations import InMemoryObservationStore
from anthill.knowledge.skills import DEFAULT_SKILL_REGISTRY, SkillRegistry, SkillSessionState
from anthill.network.capabilities import (
    CapabilityRegistry,
)
from anthill.network.context import TopologyPool
from anthill.network.gateway import GatekeepingReadGateway


async def run_diagnosis(
    *,
    case: CaseRecord,
    scope: InvestigationScope,
    case_context: CaseContext,
    network_context: TopologyPool,
    capabilities: CapabilityRegistry,
    epochs: ContextEpochs,
    ledger: InMemoryEvidenceLedger,
    model: StructuredModel,
    trace: DiagnosisTrace,
    budget: BudgetLedger,
    read_deadline: float,
    read_wall_time_seconds: int,
    max_rounds: int,
    inventory: AttestedInventory,
    scoping_only: bool,
    scoping_limits: ScopingLimits,
    delegated_scoping_limits: ScopingLimits,
    allow_model_raw_output: bool,
    read_gateway: Callable[
        [CaseRecord, InMemoryObservationStore, str], GatekeepingReadGateway
    ],
    assemble: AssembleDelegation[VerificationHost],
    persist_material: Callable[
        [DomainTransaction, str, InMemoryObservationStore, InMemoryEvidenceLedger], None
    ],
    skill_registry: SkillRegistry | None = None,
    validate_conclusion: Callable[[DiagnosisResult], None] | None = None,
    gate_gda_reads_until_first_handoff: bool = True,
    first_action_batch: bool = True,
) -> CaseRunResult:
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
        interpreter=ObservationInterpreter(capabilities),
        skill_state=skill_state,
        read_deadline=read_deadline,
        model_seconds=getattr(model, "remaining_seconds", lambda: None),
        allow_model_raw_output=allow_model_raw_output,
        gate_gda_reads_until_first_handoff=gate_gda_reads_until_first_handoff,
    )
    model_calls_remaining = getattr(model, "remaining_calls", lambda: None)
    progress = ProgressAndStallTracker(session, lambda: projector.read_relation_projection())
    read_coordinator = DiagnosisReadCoordinator(
        session, progress, read_gateway, persist_material, read_wall_time_seconds,
    )

    session.start()
    projector = DiagnosisContextProjector(
        session, ScopingContext(), progress, probe_gw,
    )
    progress.known_context = progress.trusted_context(relations=projector.structural_projection())

    scoping_runner = ScopingRunner(
        session, projector, progress, read_coordinator, model, probe_gw,
        scoping_limits, delegated_scoping_limits, model_calls_remaining, scoping_only,
    )

    failure_already_persisted = False
    admission = None
    try:
        scoping = await scoping_runner.initialize_scoping()
        integrity_failure = session.archive_failed or scoping.stop_reason in {
            "SCOPING_READ_COMMIT_FAILED", "RAW_OUTPUT_ARCHIVE_FAILED",
            "MODEL_CASE_CONTEXT_CHANGED", "DIAGNOSIS_READ_SCOPE_CHANGED", "SCOPING_EPOCH_CHANGED",
            "TOPOLOGY_COMMIT_REJECTED",
        }
        if integrity_failure:
            stop = DiagnosisStop(scoping.stop_reason, scoping.stop_reason, failure_stage="HOST_EXECUTION")
        elif scoping_only:
            stop = DiagnosisStop("SCOPING_ONLY", "Scoping handoff saved.")
        elif session.read_seconds() <= 0 or model_calls_remaining() == 0:
            stop = DiagnosisStop(scoping.stop_reason, scoping.stop_reason)
        elif scoping.stop_reason == "MODEL_TOOLS_UNSUPPORTED":
            stop = DiagnosisStop(scoping.stop_reason, scoping.stop_reason, failure_stage="MODEL")
        else:
            session.access = session.local_access(
                f"diagnosis.general:{uuid4().hex}", session.read_seconds, raw_role="general",
                relations=projector.read_relation_projection, query_path=projector.query_path,
            )
            if session.access is not None:
                session.access.topology_devices = lambda: frozenset(
                    device for device in session.scope.observation_targets if session.case.task.can_read(device)
                )
                session.access.permits_observation = lambda row: (
                    session.permits_relation_source(row)
                    and (not session.scope.observation_targets or session.scope.observes(row.device))
                )
                session.access.reasoning_graph = lambda refs: projector.reasoning_graph(refs=refs)
            actions = DiagnosisActionExecutor(session, progress)
            admission = TurnAdmissionService(
                session, projector, progress, read_coordinator, scoping_runner, model_calls_remaining,
                {symptom.symptom_type for symptom in case.task.goal.symptoms},
                validate_conclusion, _bind_delivered_route_input,
            )
            installed_verification_operations = VERIFICATION_OPERATIONS & session.capabilities.operations
            verification_operations = (
                installed_verification_operations & session.case.task.allowed_operations
            ) - session.case.task.denied_operations
            verification = VerificationRunner(
                session, progress, read_coordinator, model, assemble, probe_gw, max_rounds,
                installed_verification_operations, verification_operations,
                projector, scoping_runner,
            )

            def prepare_diagnosis_input() -> ContextPack:
                session.refresh_projection_evidence()
                session.refresh_obligations()
                return projector.supervisor_pack()

            stop = await GeneralDiagnosisAgent(
                model, first_action_batch=first_action_batch, capabilities=capabilities,
            ).run(
                context_pack=prepare_diagnosis_input,
                verify_hypothesis=verification.execute_verification,
                verification_operations=verification_operations,
                revise_scope=actions.review_scope,
                read_network=read_coordinator.execute_read,
                read_cli=read_coordinator.execute_cli_read,
                load_skill=actions.execute_load_skill,
                inspect_evidence=actions.inspect_evidence,
                delegate_scoping=scoping_runner.delegate_scoping,
                evidence_input=admission.take_general_evidence,
                record_tool_arguments=lambda payload: trace.append("native_tool_arguments", payload),
                record_tool_batch=lambda payload: trace.append("native_tool_batch", payload),
                evidence_delivered=admission.note_general_delivery,
                evidence_prepare=admission.prepare_general_evidence,
                evidence_dispatch=admission.dispatch_general_evidence,
                execute_pool_batch=lambda calls, revision, invocation: admission.execute_pool_batch(
                    actions, calls, revision, invocation,
                ),
                review_turn=admission.review_turn,
                review_native_action=admission.review_native_action,
                review_reasoning=lambda delta, revision, stop, call, defer: admission.review_reasoning(
                    delta, revision, stop, call, defer_progress=defer,
                ),
                review_native_decision=admission.review_native_decision,
                required_stop=progress.required_stop,
                try_replan=lambda pack: not progress.replanning_used
                and bool(projector.replanning_paths(pack)),
                awaiting_progress_delivery=lambda: (
                    progress.pending_evidence_progress or progress.verification_settlement is not None
                ),
                reasoning_receipt=lambda: admission.reasoning_receipt,
                action_receipt=admission.action_receipt,
                committed_hypothesis_refs=lambda: sorted(session.known_hypotheses),
                delivered_hypothesis_findings=lambda: session.delivered_question_basis,
                current_hypothesis_evidence=lambda: session.current_general_evidence().keys(),
                record_correction=admission.record_correction,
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
        failure_already_persisted = True
        stop = DiagnosisStop(
            "DIAGNOSIS_HOST_FAILED", str(exc), failure_stage="HOST_EXECUTION",
        )

    finally:
        if admission is not None:
            admission.settle_unconfirmed_progress()
    return finalize_diagnosis(
        session=session, projector=projector, stop=stop,
        no_progress=progress.no_progress,
        consecutive_rejections=admission.admission_state["consecutive_rejections"] if admission else 0,
        persist_material=persist_material,
        failure_already_persisted=failure_already_persisted,
    )
