"""Case-side authority and persistence for the diagnosis supervisor's tools."""

from asyncio import CancelledError
from collections.abc import Callable
from sqlite3 import Error as SQLiteError
from uuid import uuid4

from anthill.case.assembly import AssembleDelegation
from anthill.case.budget import BudgetLedger, protected_resources, set_protected_resources
from anthill.contracts.enums import BudgetResource
from anthill.case.diagnosis_trace import DiagnosisTrace
from anthill.case.inventory import AttestedInventory
from anthill.case.orchestration.action_executor import DiagnosisActionExecutor
from anthill.case.orchestration.context_projector import (
    DiagnosisContextProjector,
    ScopingContext,
)
from anthill.case.orchestration.dynamic_scoping import (
    ScopingLimits,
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
from anthill.case.orchestration.turn_admission import (
    TurnAdmissionService,
)
from anthill.case.orchestration.turn_admission import (
    _cli_admission_issue as _cli_admission_issue,
)
from anthill.case.orchestration.verification_host import VerificationHost
from anthill.case.orchestration.verification_runner import (
    VerificationRunner,
)
from anthill.case.sqlite_store import DomainTransaction
from anthill.contracts.case import CaseRecord
from anthill.contracts.commands import CaseRunResult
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
from anthill.knowledge.paper_kb.delivery import GUIDANCE_FIELD, PaperPlan
from anthill.knowledge.skills import SkillRegistry, SkillSessionState, default_skill_registry
from anthill.network.capabilities import (
    CapabilityRegistry,
)
from anthill.network.context import TopologyPool
from anthill.network.gateway import GatekeepingReadGateway


async def run_diagnosis(
    *,
    case: CaseRecord,
    scope: InvestigationScope,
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
    paper_plan: PaperPlan | None = None,
    validate_conclusion: Callable[[DiagnosisResult], None] | None = None,
    first_action_batch: bool = True,
) -> CaseRunResult:
    probe_gw = read_gateway(case, InMemoryObservationStore(), "diagnosis.general")
    device_platforms = frozenset(getattr(probe_gw, "_device_platforms", {}).values())
    skill_state = SkillSessionState(
        registry=default_skill_registry() if skill_registry is None else skill_registry,
        platforms=device_platforms,
        protocol_domains=frozenset(scope.protocol_domains),
        capabilities=capabilities,
        allowed_operations=frozenset(case.task.allowed_operations - case.task.denied_operations),
    )
    session = DiagnosisSession(
        case=case,
        scope=scope,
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
        validate_read_request=probe_gw.validate_request,
    )
    model_calls_remaining = getattr(model, "remaining_calls", lambda: None)

    def settlement_calls() -> int:
        return protected_resources(budget, "settlement").get(BudgetResource.LLM_CALL, 0)

    def begin_settlement() -> None:
        if protected_resources(budget, "settlement"):
            set_protected_resources(budget, "settlement", {})
            trace.append("settlement_budget_opened", {}, commit=session.persist_budget)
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
            "MODEL_CASE_CONTEXT_CHANGED", "DIAGNOSIS_READ_SCOPE_CHANGED",
            "TOPOLOGY_CONTEXT_CHANGED", "SCOPING_EPOCH_CHANGED",
            "TOPOLOGY_COMMIT_REJECTED",
        }
        if integrity_failure:
            stop = DiagnosisStop(scoping.stop_reason, scoping.stop_reason, failure_stage="HOST_EXECUTION")
        elif scoping.stop_reason == "SCOPING_INTERACTION_RECORD_FAILED":
            # A usable observation can already be committed, but this is not a
            # successful handoff or permission to start more investigation.
            stop = DiagnosisStop(
                scoping.stop_reason,
                "Initial Scoping stopped because its required interaction record could not be saved. "
                "Committed observations and budget state were retained.",
                trigger=scoping.stop_reason, terminal_response="unavailable",
            )
        elif scoping_only:
            stop = DiagnosisStop("SCOPING_ONLY", "Scoping handoff saved.")
        elif session.read_seconds() <= 0 or model_calls_remaining() == 0 and not settlement_calls():
            stop_code = (
                scoping.stop_reason if scoping.stop_reason in {"SCOPING_DEADLINE", "LLM_CASE_DEADLINE"}
                else "LLM_CASE_DEADLINE" if session.read_seconds() <= 0
                else "LLM_CALL_BUDGET_EXHAUSTED"
            )
            stop = DiagnosisStop(
                stop_code, "Diagnosis could not start after the scoping handoff.",
                trigger=stop_code, terminal_response="unavailable",
                secondary_causes=(scoping.stop_reason,) if scoping.stop_reason != stop_code else (),
            )
        elif scoping.stop_reason == "MODEL_TOOLS_UNSUPPORTED":
            stop = DiagnosisStop(scoping.stop_reason, scoping.stop_reason, failure_stage="MODEL")
        else:
            session.access = session.local_access(
                f"diagnosis.general:{uuid4().hex}", session.read_seconds, raw_role="general",
                relations=projector.read_relation_projection, query_path=projector.query_path,
            )
            if session.access is not None:
                session.access.topology_devices = session.readable_devices
                session.access.permits_observation = session.permits_relation_source
                session.access.recall_rows = projector.recall_rows
                session.access.topology_query_stamp = lambda: projector.topology_query_stamp(
                    session.access, session.permits_relation_source,
                )
            actions = DiagnosisActionExecutor(session, progress)
            admission = TurnAdmissionService(
                session, projector, progress, read_coordinator, scoping_runner, model_calls_remaining,
                {symptom.symptom_type for symptom in case.task.goal.symptoms},
                validate_conclusion,
            )
            verification = VerificationRunner(
                session, progress, read_coordinator, model, assemble, probe_gw, max_rounds,
                projector, scoping_runner,
            )

            def prepare_diagnosis_input() -> ContextPack:
                session.refresh_projection_evidence()
                return projector.supervisor_pack()

            if paper_plan is not None:
                trace.append("paper_retrieval_plan", paper_plan.receipt())

            def paper_input(pack: ContextPack) -> dict:
                view = projector.model_input(pack)
                assert paper_plan is not None
                payload = paper_plan.payload
                visible = {
                    row.observation_id for row in pack.evidence_summary
                    if row.active and str(row.epoch_match) == "MATCH" and row.fact
                }
                usable = any(
                    observation.observation_id in visible
                    and str(observation.status) == "SUCCEEDED"
                    and not observation.truncated
                    and str(observation.raw_archive_status) != "FAILED"
                    and (
                        str(observation.operation) != "READ_CLI"
                        or any(
                            str(ref.stream) == "stdout"
                            and ref.capture_complete
                            and not ref.truncated and ref.captured_bytes > 0
                            for ref in observation.raw_output_refs
                        )
                    )
                    for observation in pack.observation_summary
                )
                if payload is None or not usable:
                    return view
                # Never extend the authoritative evidence, permissions or action menu.
                return {**view, GUIDANCE_FIELD: payload}

            def record_paper(current: dict, invocation: str, event: str) -> None:
                assert paper_plan is not None
                item = current.get("context_pack", {}).get(GUIDANCE_FIELD)
                if item is None:
                    return
                if current.get("final_turn") or item != paper_plan.payload:
                    raise RuntimeError("unexpected paper guidance in the actual diagnosis envelope")
                trace.append(event, {
                    "invocation": invocation,
                    "mode": paper_plan.mode,
                    "guidance_sha256": paper_plan.digest,
                    "note_hashes": list(paper_plan.note_hashes),
                })

            def paper_dispatch(current: dict, invocation: str, results: tuple[dict, ...]) -> None:
                admission.dispatch_general_evidence(current, invocation, results)
                record_paper(current, invocation, "paper_retrieval_dispatched")

            def paper_delivery(current: dict, invocation: str, results: tuple[dict, ...]) -> None:
                admission.note_general_delivery(current, invocation, results)
                record_paper(current, invocation, "paper_retrieval_confirmed")

            stop = await GeneralDiagnosisAgent(
                model, first_action_batch=first_action_batch, capabilities=capabilities,
            ).run(
                context_pack=prepare_diagnosis_input,
                verify_hypothesis=verification.execute_verification,
                can_disclose_report=projector.can_disclose_report,
                revise_scope=actions.review_scope,
                read_network=read_coordinator.execute_read,
                read_cli=read_coordinator.execute_cli_read,
                load_skill=actions.execute_load_skill,
                inspect_evidence=actions.inspect_evidence,
                delegate_scoping=scoping_runner.delegate_scoping,
                evidence_input=admission.take_general_evidence,
                record_tool_arguments=lambda payload: trace.append("native_tool_arguments", payload),
                record_tool_batch=lambda payload: trace.append("native_tool_batch", payload),
                evidence_delivered=paper_delivery if paper_plan else admission.note_general_delivery,
                evidence_prepare=admission.prepare_general_evidence,
                evidence_dispatch=paper_dispatch if paper_plan else admission.dispatch_general_evidence,
                evidence_release=(
                    lambda: session.access.release_working_set(retain_unconfirmed=True)
                ) if session.access else None,
                evidence_transport_rejected=getattr(session.access, "release_raw_dispatch", None),
                authorize_wire=admission.authorize_general_wire,
                annotate_wire=admission.annotate_general_wire if session.access else None,
                authorize_wire_material=admission.authorize_general_material,
                delivery_actor=session.access.actor if session.access else None,
                execute_pool_batch=lambda calls, revision, invocation, record_result: admission.execute_pool_batch(
                    actions, calls, revision, invocation, record_result=record_result,
                ),
                execute_observe_batch=lambda calls, revision, invocation, record_result: admission.execute_observe_batch(
                    calls, revision, invocation, record_result=record_result,
                ),
                finish_action_batch=admission.finish_action_batch,
                review_turn=admission.review_turn,
                review_native_action=admission.review_native_action,
                review_reasoning=lambda delta, revision, stop, call, defer: admission.review_reasoning(
                    delta, revision, stop, call, defer_progress=defer,
                ),
                review_native_decision=admission.review_native_decision,
                required_stop=progress.required_stop,
                settlement_calls=settlement_calls,
                begin_settlement=begin_settlement,
                replanning_paths=projector.replanning_paths,
                awaiting_progress_delivery=lambda: (
                    progress.pending_evidence_progress or progress.verification_settlement is not None
                ),
                reasoning_receipt=lambda: admission.reasoning_receipt,
                action_receipt=admission.action_receipt,
                committed_hypothesis_refs=lambda: sorted(session.known_hypotheses),
                record_correction=admission.record_correction,
                model_input=paper_input if paper_plan else projector.model_input,
                bind_history=admission.bind_general_history,
                bind_recall_history=lambda history: setattr(projector, "history_for_recall", history),
                record_interaction=trace.append,
            )
    except CancelledError:
        set_protected_resources(budget, "verification", {})
        set_protected_resources(budget, "settlement", {})
        finalize_diagnosis(
            session=session, projector=projector,
            stop=DiagnosisStop("CANCELLED", "Diagnosis execution was cancelled."),
            no_progress=progress.no_progress,
            consecutive_rejections=admission.admission_state["consecutive_rejections"] if admission else 0,
            persist_material=persist_material,
        )
        raise
    except Exception as exc:
        if str(exc) == "DIAGNOSIS_COMMIT_UNCONFIRMED":
            raise
        if session.case.diagnosis_result is not None:
            stop = DiagnosisStop(
                "POST_COMMIT_EXECUTION_FAILED", str(exc), failure_stage="HOST_EXECUTION",
            )
        else:
            # Keep the first engineering failure if SQLite also cannot record it.
            try:
                set_protected_resources(budget, "verification", {})
                set_protected_resources(budget, "settlement", {})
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
        set_protected_resources(budget, "verification", {})
        set_protected_resources(budget, "settlement", {})
    return finalize_diagnosis(
        session=session, projector=projector, stop=stop,
        no_progress=progress.no_progress,
        consecutive_rejections=admission.admission_state["consecutive_rejections"] if admission else 0,
        persist_material=persist_material,
        failure_already_persisted=failure_already_persisted,
    )
