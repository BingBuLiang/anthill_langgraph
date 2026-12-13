"""Assemble, start and finalize the diagnosis in the current Case."""

from asyncio import CancelledError
from collections.abc import Callable
from sqlite3 import Error as SQLiteError

from anthill.agents.registry import AgentRoleRegistry
from anthill.host.budget import BudgetLedger, set_protected_resources
from anthill.contracts.enums import CaseStatus
from anthill.reasoning.epistemic_state import EpistemicState
from anthill.infrastructure.diagnosis_trace import DiagnosisTrace
from anthill.network.inventory import AttestedInventory
from anthill.host.diagnosis import execute_diagnosis
from anthill.case.orchestration.context_projector import (
    DiagnosisContextProjector,
    ScopingContext,
)
from anthill.case.orchestration.dynamic_scoping import (
    ScopingLimits,
)
from anthill.case.finalizer import (
    finalize_diagnosis,
)
from anthill.case.orchestration.read_coordinator import (
    DiagnosisReadCoordinator,
)
from anthill.case.orchestration.scoping_runner import ScopingRunner
from anthill.host.diagnosis_session import (
    DiagnosisSession,
)
from anthill.case.orchestration.turn_admission import (
    TurnAdmissionService,
)
from anthill.host.verification_host import IssueVerification
from anthill.infrastructure.storage.sqlite_store import DomainTransaction
from anthill.contracts.case import CaseRecord
from anthill.contracts.commands import CaseRunResult
from anthill.communication.messages import AgentEndpoint
from anthill.contracts.context_pack import (
    ContextEpochs,
)
from anthill.contracts.diagnosis import (
    DiagnosisResult,
)
from anthill.contracts.errors import (
    ContractViolation,
)
from anthill.contracts.scopes import InvestigationScope
from anthill.host.structured import StructuredModel
from anthill.diagnosis.general_diagnosis.supervisor import (
    DiagnosisStop,
)
from anthill.diagnosis.scoping.agent import ModelScopingAgent
from anthill.evidence.interpreter import ObservationInterpreter
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.evidence.observations import InMemoryObservationStore
from anthill.knowledge.skills import DEFAULT_SKILL_REGISTRY, SkillRegistry, SkillSessionState
from anthill.network.capabilities import (
    CapabilityRegistry,
)
from anthill.topology.pool import TopologyPool
from anthill.network.gateway import GatekeepingReadGateway


def start_diagnosis(session: DiagnosisSession) -> None:
    session.epistemic = EpistemicState(case_id=session.case.case_id)
    running = session.case.advance(CaseStatus.RUNNING)
    if session.store is not None:
        with session.store.transaction() as tx:
            try:
                revision, persisted_budget = tx.budget(session.case.case_id, "VERIFICATION")
            except KeyError as exc:
                raise ContractViolation("DIAGNOSIS_INITIAL_BUDGET_MISSING") from exc
            if revision != session.budget_revision or persisted_budget != session.budget:
                raise ContractViolation("DIAGNOSIS_INITIAL_BUDGET_MISMATCH")
            tx.replace(running, session.case.revision)
            tx.append_inventory(session.case.case_id, session.inventory)
    session.case = running


async def run_diagnosis(
    *,
    case: CaseRecord,
    scope: InvestigationScope,
    network_context: TopologyPool,
    capabilities: CapabilityRegistry,
    epochs: ContextEpochs,
    ledger: InMemoryEvidenceLedger,
    model: StructuredModel,
    roles: AgentRoleRegistry,
    trace: DiagnosisTrace,
    budget: BudgetLedger,
    read_deadline: float | None,
    read_wall_time_seconds: int,
    max_rounds: int | None,
    inventory: AttestedInventory,
    scoping_only: bool,
    scoping_limits: ScopingLimits,
    delegated_scoping_limits: ScopingLimits,
    allow_model_raw_output: bool,
    read_gateway: Callable[
        [CaseRecord, InMemoryObservationStore, str], GatekeepingReadGateway
    ],
    issue_verification: IssueVerification,
    persist_material: Callable[
        [DomainTransaction, str, InMemoryObservationStore, InMemoryEvidenceLedger], None
    ],
    skill_registry: SkillRegistry | None = None,
    validate_conclusion: Callable[[DiagnosisResult], None] | None = None,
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
        single_read_timeout=read_wall_time_seconds,
        model_seconds=getattr(model, "remaining_seconds", lambda: None),
        allow_model_raw_output=allow_model_raw_output,
        validate_read_request=probe_gw.validate_request,
        wide_initial_topology=scoping_limits.wide_topology,
        general_endpoint=(
            None if scoping_only else AgentEndpoint(
                role="diagnosis.general",
            )
        ),
    )
    model_calls_remaining = getattr(model, "remaining_calls", lambda: None)

    read_coordinator = DiagnosisReadCoordinator(
        session, read_gateway, persist_material,
    )

    start_diagnosis(session)
    projector = DiagnosisContextProjector(
        session, ScopingContext(), probe_gw,
    )

    scoping_runner = ScopingRunner(
        session, projector, read_coordinator, model, probe_gw,
        scoping_limits, delegated_scoping_limits, model_calls_remaining,
        agent=ModelScopingAgent(model, roles=roles), scoping_only=scoping_only,
    )

    failure_already_persisted = False
    admission = TurnAdmissionService(
        session, projector, read_coordinator, scoping_runner, model_calls_remaining,
        {symptom.symptom_type for symptom in case.task.goal.symptoms}, validate_conclusion,
    )
    try:
        stop = await execute_diagnosis(
            session, admission, model=model, roles=roles, probe_gw=probe_gw,
            issue_verification=issue_verification, max_rounds=max_rounds,
            scoping_only=scoping_only, first_action_batch=first_action_batch,
        )
    except CancelledError:
        set_protected_resources(budget, "verification", {})
        set_protected_resources(budget, "settlement", {})
        finalize_diagnosis(
            session=session, projector=projector,
            stop=DiagnosisStop("CANCELLED", "Diagnosis execution was cancelled."),
            consecutive_rejections=admission.admission_state["consecutive_rejections"],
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
        set_protected_resources(budget, "verification", {})
        set_protected_resources(budget, "settlement", {})
    return finalize_diagnosis(
        session=session, projector=projector, stop=stop,
        consecutive_rejections=admission.admission_state["consecutive_rejections"],
        persist_material=persist_material,
        failure_already_persisted=failure_already_persisted,
    )
