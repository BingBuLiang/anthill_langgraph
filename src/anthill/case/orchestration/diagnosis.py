"""Case-side authority and persistence for the diagnosis supervisor's tools."""

from collections.abc import Callable, Mapping, Sequence
from ipaddress import ip_address
from typing import TYPE_CHECKING

from anthill.case.budget import BudgetLedger
from anthill.case.context_pack import build_context_pack
from anthill.case.diagnosis_trace import DiagnosisTrace
from anthill.case.discovery import DiscoveryPass
from anthill.case.scoping import revise_scope
from anthill.case.sqlite_store import DomainTransaction
from anthill.contracts.case import CaseRecord
from anthill.contracts.claims import AtomicClaim
from anthill.contracts.commands import CaseRunResult
from anthill.contracts.context import CaseContext
from anthill.contracts.context_pack import ContextEpochs, ContextPack, EpochMatch
from anthill.contracts.enums import BudgetResource, CaseStatus
from anthill.contracts.errors import (
    BudgetExceeded,
    ContractViolation,
    PermissionDenied,
    UnsupportedCapability,
)
from anthill.contracts.findings import VerificationFinding
from anthill.contracts.goals import GoalResolutionStatus, VerificationGoal, VerificationReport
from anthill.contracts.scopes import InvestigationScope, InvestigationTarget, ScopeExpansionRequest
from anthill.diagnosis.agents.structured import StructuredModel
from anthill.diagnosis.general_diagnosis.supervisor import GeneralDiagnosisAgent
from anthill.diagnosis.hypothesis_verification import HypothesisVerificationAgent
from anthill.diagnosis.hypothesis_verification.planner import ModelVerificationPlanner
from anthill.diagnosis.hypothesis_verification.tool import (
    VerificationCall,
    VerificationWork,
    VerifyHypothesisTool,
)
from anthill.evidence.interpreter import ObservationInterpreter
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.evidence.observations import InMemoryObservationStore
from anthill.network.capabilities import READ_BGP_PEER, READ_BGP_ROUTE, CapabilityRegistry
from anthill.network.context import NetworkContextView

if TYPE_CHECKING:
    from anthill.case.application import _Assembly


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
    quotas: Mapping[BudgetResource, int],
    max_rounds: int,
    assemble: Callable[
        [InvestigationScope, VerificationGoal, Sequence[InvestigationTarget], BudgetLedger, str],
        "_Assembly",
    ],
    persist_material: Callable[
        [DomainTransaction, str, InMemoryObservationStore, InMemoryEvidenceLedger], None
    ],
) -> CaseRunResult:
    budget = BudgetLedger({**quotas, BudgetResource.SCOPE_PIVOT: 1})
    store = trace.store
    budget_revision = 0
    current: dict[str, tuple[AtomicClaim, VerificationFinding]] = {}
    goal_ids: set[str] = set()
    if store is not None:
        with store.transaction() as tx:
            tx.create_budget(case.case_id, "VERIFICATION", budget)

    def persist_budget(tx: DomainTransaction) -> None:
        nonlocal budget_revision
        tx.replace_budget(case.case_id, "VERIFICATION", budget, expected_revision=budget_revision)
        budget_revision, _ = tx.budget(case.case_id, "VERIFICATION")

    def pack() -> ContextPack:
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
            findings=tuple(current.values()),
            discovery=discovery if discovery is None or discovery.scope == scope else None,
        )
        return result.model_copy(
            update={
                "finding_summary": tuple(
                    item
                    for item in result.finding_summary
                    if item.epoch_match is EpochMatch.MATCH and not item.unavailable_evidence_refs
                ),
            }
        )

    async def review_scope(request: ScopeExpansionRequest) -> str:
        nonlocal scope
        lease = f"scope:{request.request_id}"
        quota = {BudgetResource.SCOPE_PIVOT: 1}
        try:
            candidate = revise_scope(scope, request, task=case.task)
            if candidate == scope:
                return "SCOPE_UNCHANGED"
            budget.reserve(lease, quota)
            budget.commit(lease, quota)
        except (BudgetExceeded, ContractViolation, PermissionDenied) as exc:
            trace.append("scope_review", {"request_id": request.request_id, "reason": str(exc)})
            return str(exc)
        if store is not None:
            with store.transaction() as tx:
                tx.replace_scope(candidate, expected_revision=scope.revision)
                persist_budget(tx)
        scope = candidate
        current.clear()
        trace.record("scope_revised", scope)
        return f"SCOPE_REVISED: {scope.scope_id} revision {scope.revision}"

    def authorize(call: VerificationCall) -> VerificationWork | VerificationReport:
        goal = call.goal
        try:
            if goal.goal_id in goal_ids:
                raise ContractViolation("DUPLICATE_GOAL_ID")
            goal_ids.add(goal.goal_id)
            if goal.evaluation_context_ref != f"eval:{case.case_id}":
                raise ContractViolation("EVALUATION_CONTEXT_MISMATCH")
            if call.requested_operation not in {READ_BGP_ROUTE, READ_BGP_PEER}:
                raise UnsupportedCapability(
                    f"No end-to-end checker and read path for {call.requested_operation}"
                )
            for target in call.targets:
                if target.peer is not None:
                    try:
                        ip_address(target.peer)
                    except ValueError as exc:
                        raise ContractViolation(
                            "UNKNOWN_PEER_IP: use a concrete peer IP from approved context"
                        ) from exc
            context = pack()
            if not set(goal.finding_refs).issubset(
                item.finding.finding_id for item in context.finding_summary
            ):
                raise ContractViolation("UNAVAILABLE_FINDING_REF")
            if not set(goal.evidence_refs).issubset(
                item.evidence_id
                for item in context.evidence_summary
                if item.active and item.epoch_match is EpochMatch.MATCH
            ):
                raise ContractViolation("UNAVAILABLE_EVIDENCE_REF")
            assembly = assemble(scope, goal, call.targets, budget, call.requested_operation)
        except (BudgetExceeded, ContractViolation, PermissionDenied, UnsupportedCapability) as exc:
            stop = (
                "UNSUPPORTED" if isinstance(exc, UnsupportedCapability) else "ASSIGNMENT_REJECTED"
            )
            report = VerificationReport(
                case_id=case.case_id,
                goal_id=goal.goal_id,
                assignment_ref=f"unissued:{goal.goal_id}",
                status=GoalResolutionStatus.BLOCKED,
                answer=stop,
                stop_reason=stop,
                rounds=0,
                decision_impact=goal.expected_decision_impact,
                reason_codes=(stop,),
                unresolved_conditions=(str(exc),),
                unresolved_unknown_refs=goal.critical_unknown_refs,
            )
            trace.record("verification_report", report)
            return report
        if store is not None:
            with store.transaction() as tx:
                persist_budget(tx)
        trace.record("verification_assignment", assembly.assignment)
        planner = ModelVerificationPlanner(
            model,
            assembly.assignment,
            assembly.host.runtime.resolver.predicates,
            context,
            record=trace.record,
        )
        worker = HypothesisVerificationAgent(
            planner=planner,
            host=assembly.host,
            gateway=assembly.gateway,
            interpreter=ObservationInterpreter(capabilities),
            max_rounds=max_rounds,
            retry_rejected_claims=True,
        )

        def commit(report: VerificationReport | None) -> None:
            if store is not None:
                with store.transaction() as tx:
                    persist_material(tx, case.case_id, assembly.observations, ledger)
                    persist_budget(tx)
                    for finding in assembly.findings.all():
                        tx.append_finding(case.case_id, finding)
            if report is None:
                return
            pairs: dict[str, tuple[AtomicClaim, VerificationFinding]] = {}
            for ref in report.finding_refs:
                claim = assembly.host.claim_for_finding(ref)
                finding = assembly.findings.get(ref)
                if claim is not None and finding is not None:
                    pairs[finding.claim_id] = (claim, finding)
            for claim, finding in pairs.values():
                if assembly.host.current_findings(assembly.assignment, ((claim, finding),)):
                    current[finding.claim_id] = (claim, finding)
            trace.record("verification_report", report)

        return VerificationWork(assembly.assignment, worker, commit)

    stop = await GeneralDiagnosisAgent(model).run(
        context_pack=pack,
        verify_hypothesis=VerifyHypothesisTool(authorize),
        revise_scope=review_scope,
        record=trace.record,
    )
    trace.append(
        "diagnosis_stopped",
        {
            "reason": stop,
            "verification_budget_used": {key.value: value for key, value in budget.used.items()},
            "verification_budget_limits": {
                key.value: value for key, value in budget.limits.items()
            },
        },
    )
    if store is not None:
        with store.transaction() as tx:
            tx.replace(
                case.model_copy(
                    update={
                        "status": CaseStatus.ABSTAINED,
                        "revision": case.revision + 1,
                    }
                ),
                expected_revision=case.revision,
            )
    return CaseRunResult(
        case_id=case.case_id,
        status=CaseStatus.ABSTAINED,
        diagnosis_ref=f"diagnosis-trace:{case.case_id}",
        rendered_answer=f"ABSTAINED: {stop}",
        context_pack=pack(),
        diagnosis_trace=tuple(trace.events),
    )
