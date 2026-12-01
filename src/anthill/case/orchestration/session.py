"""Mutable state and persistence shared by the diagnosis collaborators."""

from collections.abc import Callable
from dataclasses import dataclass, field
from time import monotonic
from typing import Protocol

from pydantic import JsonValue

from anthill.case.budget import BudgetLedger
from anthill.case.diagnosis_trace import DiagnosisTrace
from anthill.case.discovery import DiscoveryPass
from anthill.case.epistemic_history import EpistemicCommit
from anthill.case.evidence_access import EvidenceAccess
from anthill.case.inventory import AttestedInventory
from anthill.case.orchestration.diagnosis_read import (
    AdmittedDiagnosisRead,
)
from anthill.case.orchestration.epistemic_state import (
    EpistemicState,
)
from anthill.case.orchestration.verification_host import (
    VerificationHost,
)
from anthill.case.policies.permissions import ReadPermissionPolicy
from anthill.case.sqlite_store import DomainTransaction, SQLiteDomainStore
from anthill.contracts.case import CaseRecord
from anthill.contracts.claims import AtomicClaim
from anthill.contracts.context import CaseContext
from anthill.contracts.context_pack import (
    ContextEpochs,
    ContextPack,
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
    BudgetResource,
    CaseStatus,
)
from anthill.contracts.errors import (
    ContractViolation,
    PermissionDenied,
    UnsupportedCapability,
)
from anthill.contracts.evidence_access import (
    EvidenceAction,
)
from anthill.contracts.findings import VerificationFinding
from anthill.contracts.goals import (
    VerificationAssignment,
    VerificationReport,
)
from anthill.contracts.observations import ObservationRecord
from anthill.contracts.paths import PathGoal, PathResult
from anthill.contracts.scopes import InvestigationScope
from anthill.contracts.scoping import (
    ScopingGoal,
    ScopingResult,
)
from anthill.diagnosis.general_diagnosis.supervisor import (
    DiagnosisTurn,
)
from anthill.evidence.interpreter import ObservationInterpreter
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.knowledge.skills import SkillSessionState
from anthill.network.capabilities import (
    CapabilityRegistry,
)
from anthill.network.context import NetworkContextView
from anthill.network.relation_projection import RelationProjection


class _QueryPath(Protocol):
    def __call__(
        self, requested: PathGoal | None, *, goal: PathGoal | None, seconds: float,
    ) -> PathResult: ...


@dataclass
class DiagnosisSession:
    case: CaseRecord
    scope: InvestigationScope
    case_context: CaseContext
    network_context: NetworkContextView
    capabilities: CapabilityRegistry
    epochs: ContextEpochs
    ledger: InMemoryEvidenceLedger
    trace: DiagnosisTrace
    store: SQLiteDomainStore | None
    budget: BudgetLedger
    inventory: AttestedInventory
    discovery: DiscoveryPass | None
    interpreter: ObservationInterpreter
    skill_state: SkillSessionState
    epistemic: EpistemicState
    read_deadline: float
    model_seconds: Callable[[], float | None]
    allow_model_raw_output: bool
    budget_revision: int = 0
    case_skill_loads: int = 0
    access: EvidenceAccess | None = None
    current: dict[str, tuple[AtomicClaim, VerificationFinding, Callable[[], bool]]] = field(default_factory=dict)
    known_hypotheses: set[str] = field(default_factory=set)
    goal_ids: set[str] = field(default_factory=set)
    assignment_hosts: list[VerificationHost] = field(default_factory=list)
    committed_observations: list[ObservationRecord] = field(default_factory=list)
    archive_failed: bool = False
    approved_turn: DiagnosisTurn | None = None
    formal_result: DiagnosisResult | None = None
    decision_conflict: bool = False
    read_feedback: ReadFeedback | None = None
    uncommitted_read: ReadFeedback | None = None
    pending_read: tuple[DiagnosisReadProposal, AdmittedDiagnosisRead] | None = None
    pending_cli_read: tuple[CliReadProposal, AdmittedDiagnosisRead] | None = None
    pending_skill_load: SkillLoadProposal | None = None
    pending_access: EvidenceAction | None = None
    pending_scoping: tuple[ScopingGoal, int, str] | None = None
    pending_verification: tuple[DiagnosisTurn, int] | None = None
    question_action: QuestionActionLink | None = None
    latest_question_result: QuestionInvestigationResult | None = None
    question_report: VerificationReport | None = None
    acknowledged_question_results: set[str] = field(default_factory=set)
    delivered_question_results: set[str] = field(default_factory=set)
    pending_question_results: dict[str, QuestionInvestigationResult] = field(default_factory=dict)
    delivered_question_basis: set[str] = field(default_factory=set)
    delivered_direct_assessments: dict[str, tuple[str, str]] = field(default_factory=dict)
    delivered_claims: set[str] = field(default_factory=set)
    completed_reports: dict[str, VerificationReport] = field(default_factory=dict)
    epistemic_commits: list[EpistemicCommit] = field(default_factory=list)
    historical_findings: dict[str, VerificationFinding] = field(default_factory=dict)
    completed_assessments: dict[str, tuple[VerificationHost, VerificationAssignment]] = field(default_factory=dict)
    hypothesis_bindings: dict[str, tuple[tuple[str, int], ...]] = field(default_factory=dict)
    assessment_hypothesis_meanings: dict[str, dict[str, tuple[str, frozenset[str]]]] = field(default_factory=dict)

    stalled_actions: dict[tuple[str, str], dict[str, JsonValue]] = field(default_factory=dict)
    stalled_devices: tuple[str, ...] = ()
    consecutive_stalls: int = 0
    no_progress: int = 0
    known_gaps: set[tuple[int, str]] = field(default_factory=set)
    known_formal_results: set[tuple[object, ...]] = field(default_factory=set)
    known_context: set[tuple[str, str]] = field(default_factory=set)
    scoping_result: ScopingResult | None = None
    scoping_history: list[ScopingResult] = field(default_factory=list)
    delivered_scoping_id: str | None = None
    previous_delegations: dict[str, tuple[object, ...]] = field(default_factory=dict)
    general_knowledge: tuple[str, ...] = ()
    general_scoping: ScopingResult | None = None
    general_questions: list[JsonValue] = field(default_factory=list)
    general_question_result: QuestionInvestigationResult | None = None
    general_basis: set[str] = field(default_factory=set)
    model_snapshot: tuple[int, int, str] | None = None
    model_context: ContextPack | None = None
    general_scoping_candidates: tuple[str, ...] = ()

    def read_seconds(self) -> float:
        remaining = self.read_deadline - monotonic()
        seconds = self.model_seconds()
        return remaining if seconds is None else min(remaining, seconds)

    def persist_failure(self, error: Exception) -> None:
        import traceback
        traceback.print_exception(error)
        details: dict[str, JsonValue] = {
            "status": CaseStatus.FAILED.value, "error_type": type(error).__name__,
            "reason": str(error),
            "budget_used": {key.value: value for key, value in self.budget.used.items()},
        }

        if self.uncommitted_read is not None:
            details.update(
                request_id=self.uncommitted_read.request.request_id,
                adapter_calls=self.uncommitted_read.adapter_calls,
                physical_reads=self.uncommitted_read.physical_reads,
                read_commit="ROLLED_BACK",
            )

        def fail(tx: DomainTransaction) -> None:
            tx.replace(self.case.advance(CaseStatus.FAILED), expected_revision=self.case.revision)

        self.trace.append("diagnosis_failed", details, commit=fail)

    def persist_budget(self, tx: DomainTransaction) -> None:
        tx.replace_budget(self.case.case_id, "VERIFICATION", self.budget, expected_revision=self.budget_revision)
        self.budget_revision, _ = tx.budget(self.case.case_id, "VERIFICATION")

    def local_access(
        self, actor: str, seconds: Callable[[], float], goal: PathGoal | None = None,
        *, access_budget: BudgetLedger | None = None, carry_delivered_text: bool = False,
        permits_observation: Callable[[ObservationRecord], bool] | None = None,
        permits_raw: Callable[[ObservationRecord], bool] | None = None,
        availability: Callable[[BudgetResource], int] | None = None,
        relations: Callable[[], RelationProjection] | None = None,
        query_path: _QueryPath | None = None,
        observation_is_fresh: Callable[[ObservationRecord], bool] | None = None,
    ) -> EvidenceAccess | None:
        if self.store is None:
            return None
        return EvidenceAccess(
            store=self.store, case=lambda: self.case, actor=actor, allow_text=self.allow_model_raw_output,
            budget=self.budget if access_budget is None else access_budget,
            trace=self.trace, epochs=self.epochs, remaining_seconds=seconds,
            permits_observation=permits_observation,
            permits_raw=permits_raw,
            project_retained_text=permits_observation is not None,
            carry_delivered_text=carry_delivered_text,
            availability=availability, observation_is_fresh=observation_is_fresh,
            persist_budget=self.persist_budget,
            relations=relations if permits_observation is None else None,
            path_query=(
                (lambda requested: query_path(requested, goal=goal, seconds=seconds()))
                if permits_observation is None and query_path is not None else None
            ),
        )

    def current_pairs(self) -> tuple[tuple[AtomicClaim, VerificationFinding], ...]:
        revised: list[JsonValue] = [
            item.model_dump(mode="json")
            for host in self.assignment_hosts for item in host.refresh_obligations()
        ]
        if revised:
            self.trace.append("verification_obligations_revised", {"obligations": revised})
        return tuple((claim, finding) for claim, finding, applies in self.current.values() if applies())

    def active_evidence_ids(self) -> frozenset[str]:
        return frozenset(item.evidence_id for item in self.ledger.active_for_case(self.case.case_id))

    def record_question_result(self, result: QuestionInvestigationResult) -> None:
        self.latest_question_result = result
        self.epistemic.record_question_result(result)

    def permits_relation_source(self, observation: ObservationRecord) -> bool:
        if observation.request is None:
            return False
        try:
            ReadPermissionPolicy(set(self.case.task.allowed_operations)).check(
                self.case.task, observation.request,
            )
        except (PermissionDenied, UnsupportedCapability, ContractViolation):
            return False
        return True

    def refresh_projection_evidence(self) -> None:
        if self.store is not None:
            with self.store.transaction(write=False) as tx:
                if self.decision_conflict:
                    stored = tx.get(self.case.case_id)
                    if stored.status is CaseStatus.RUNNING:
                        self.case = stored
                    self.decision_conflict = False
                for event in tx.case_invalidations(self.case.case_id):
                    if self.ledger.get(event.evidence_id) is not None:
                        self.ledger.record_invalidation(event)

    def require_current_read_context(
        self, tx: DomainTransaction, evidence_refs: tuple[str, ...],
    ) -> None:
        if (
            tx.scope(self.case.case_id) != self.scope
            or tx.context(self.case.case_id).revision != self.case_context.revision
        ):
            raise ContractViolation("DIAGNOSIS_READ_SCOPE_CHANGED")
        if evidence_refs and not set(evidence_refs) <= {
            row.evidence_id for row in tx.evidence(self.case.case_id)
        }:
            raise ContractViolation("DIAGNOSIS_READ_EVIDENCE_CHANGED")
