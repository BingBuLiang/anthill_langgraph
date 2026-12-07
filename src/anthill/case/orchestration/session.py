"""Mutable state and persistence shared by the diagnosis collaborators."""

from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from time import monotonic
from typing import Protocol

from pydantic import JsonValue

from anthill.case.budget import BudgetLedger
from anthill.case.diagnosis_trace import DiagnosisTrace
from anthill.case.epistemic_history import EpistemicCommit, KnowledgeProjection
from anthill.case.evidence_access import EvidenceAccess, ROLE_RAW_TURN_BYTES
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
from anthill.case.references import ReferenceIssue, resolve_evidence
from anthill.case.sqlite_store import DomainTransaction, SQLiteDomainStore
from anthill.contracts.case import CaseRecord
from anthill.contracts.claims import AtomicClaim
from anthill.contracts.context import CaseContext
from anthill.contracts.context_pack import (
    ContextEpochs,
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
from anthill.contracts.evidence import EvidenceRecord
from anthill.contracts.findings import VerificationFinding
from anthill.contracts.goals import (
    VerificationAssignment,
    VerificationReport,
)
from anthill.contracts.network import ReadRequest
from anthill.contracts.observations import ObservationRecord, OutputStream
from anthill.contracts.paths import PathGoal, PathResult
from anthill.contracts.scopes import InvestigationScope
from anthill.contracts.scoping import (
    ScopingGoal,
)
from anthill.diagnosis.general_diagnosis.supervisor import (
    DiagnosisTurn,
)
from anthill.evidence.interpreter import ObservationInterpreter
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.knowledge.skills import SkillSessionState
from anthill.network.capabilities import (
    READ_BGP_ROUTE,
    CapabilityRegistry,
)
from anthill.network.context import TopologyPool
from anthill.network.route_projection import ROUTE_PROJECTION_KINDS
from anthill.network.topology_query import TopologySelection


def _active_hypothesis_refs(hypotheses: Sequence[HypothesisStateSummary]) -> set[str]:
    return {row.ref for row in hypotheses if row.assessment not in {"REFUTED", "RETIRED"}}


def _has_relevant_assessment(
    hypotheses: Sequence[HypothesisStateSummary],
    sources: Iterable[tuple[VerificationHost, VerificationAssignment]],
    bindings: Mapping[str, tuple[tuple[str, int], ...]],
) -> bool:
    active = {
        row.ref: row.last_revision
        for row in hypotheses
        if row.ref in _active_hypothesis_refs(hypotheses)
    }
    for host, assignment in sources:
        report = host.reports.get(assignment.assignment_ref)
        if report is None or not report.agent_reported:
            continue
        bound = dict(bindings.get(assignment.assignment_ref, ()))
        if not any(
            ref in assignment.goal.hypothesis_refs and bound.get(ref) == revision
            for ref, revision in active.items()
        ):
            continue
        outcome = host.assessment_projection(assignment)
        if outcome is not None and any(
            row.assessment_id in outcome.applicable_assessment_refs
            and row.assessment_id in report.reported_assessment_refs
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
        elif (
            kind == "verification_report" and ref in started
            and payload.get("rounds", 0) and not payload.get("interaction_error")
            and payload.get("agent_reported", True) is True
            and payload.get("execution_outcome") != "FAILED"
        ):
            authority = event.get("epistemic_commit")
            if isinstance(authority, Mapping):
                assignment = authority.get("assignment")
                if isinstance(assignment, Mapping) and assignment.get("assignment_ref") == ref:
                    return True
    return False


class _QueryPath(Protocol):
    def __call__(
        self,
        requested: PathGoal | None,
        *,
        goal: PathGoal | None,
        seconds: float,
    ) -> PathResult: ...


@dataclass
class DiagnosisSession:
    case: CaseRecord
    scope: InvestigationScope
    case_context: CaseContext
    network_context: TopologyPool
    capabilities: CapabilityRegistry
    epochs: ContextEpochs
    ledger: InMemoryEvidenceLedger
    trace: DiagnosisTrace
    store: SQLiteDomainStore | None
    budget: BudgetLedger
    inventory: AttestedInventory
    interpreter: ObservationInterpreter
    skill_state: SkillSessionState
    read_deadline: float
    model_seconds: Callable[[], float | None]
    allow_model_raw_output: bool
    gate_gda_reads_until_first_handoff: bool
    epistemic: EpistemicState = field(init=False)
    budget_revision: int = 0
    case_skill_loads: int = 0
    access: EvidenceAccess | None = None
    current: dict[str, tuple[AtomicClaim, VerificationFinding, Callable[[], bool]]] = field(
        default_factory=dict
    )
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
    pending_access: tuple[EvidenceAction, tuple[str, str] | None] | None = None
    pending_scoping: tuple[ScopingGoal, int, str] | None = None
    question_action: QuestionActionLink | None = None
    latest_question_result: QuestionInvestigationResult | None = None
    question_report: VerificationReport | None = None
    acknowledged_question_results: set[str] = field(default_factory=set)
    delivered_question_results: set[str] = field(default_factory=set)
    pending_question_results: dict[str, QuestionInvestigationResult] = field(default_factory=dict)
    delivered_question_basis: set[str] = field(default_factory=set)
    delivered_cognition_claims: dict[str, int] = field(default_factory=dict)
    delivered_direct_assessments: dict[str, tuple[str, str]] = field(default_factory=dict)
    delivered_claims: set[str] = field(default_factory=set)
    delivered_structure: dict[str, dict] = field(default_factory=dict)
    verification_handoff_windows: dict[tuple[str, int, int | None], str] = field(
        default_factory=dict
    )
    completed_reports: dict[str, VerificationReport] = field(default_factory=dict)
    epistemic_commits: list[EpistemicCommit] = field(default_factory=list)
    historical_findings: dict[str, VerificationFinding] = field(default_factory=dict)
    completed_assessments: dict[str, tuple[VerificationHost, VerificationAssignment]] = field(
        default_factory=dict
    )
    hypothesis_bindings: dict[str, tuple[tuple[str, int], ...]] = field(default_factory=dict)
    assessment_hypothesis_meanings: dict[str, dict[str, tuple[str, frozenset[str]]]] = field(
        default_factory=dict
    )

    def read_seconds(self) -> float:
        remaining = self.read_deadline - monotonic()
        seconds = self.model_seconds()
        return remaining if seconds is None else min(remaining, seconds)

    def persist_failure(self, error: Exception) -> None:
        details: dict[str, JsonValue] = {
            "status": CaseStatus.FAILED.value,
            "error_type": type(error).__name__,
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
            self.persist_budget(tx)

        self.trace.append("diagnosis_failed", details, commit=fail)

    def persist_budget(self, tx: DomainTransaction) -> None:
        tx.replace_budget(
            self.case.case_id, "VERIFICATION", self.budget, expected_revision=self.budget_revision
        )
        self.budget_revision, _ = tx.budget(self.case.case_id, "VERIFICATION")

    def local_access(
        self,
        actor: str,
        seconds: Callable[[], float],
        goal: PathGoal | None = None,
        *,
        access_budget: BudgetLedger | None = None,
        raw_role: str = "general",
        raw_turn_bytes: int | None = None,
        permits_observation: Callable[[ObservationRecord], bool] | None = None,
        permits_raw: Callable[[ObservationRecord, OutputStream], bool] | None = None,
        availability: Callable[[BudgetResource], int] | None = None,
        relations: Callable[[], TopologySelection] | None = None,
        query_path: _QueryPath | None = None,
        observation_is_fresh: Callable[[ObservationRecord], bool] | None = None,
        project_route_captures: bool = False,
    ) -> EvidenceAccess | None:
        if self.store is None:
            return None
        return EvidenceAccess(
            store=self.store,
            case=lambda: self.case,
            actor=actor,
            allow_text=self.allow_model_raw_output,
            budget=self.budget if access_budget is None else access_budget,
            trace=self.trace,
            epochs=self.epochs,
            remaining_seconds=seconds,
            permits_observation=permits_observation,
            permits_raw=permits_raw,
            raw_turn_bytes=ROLE_RAW_TURN_BYTES[raw_role] if raw_turn_bytes is None else raw_turn_bytes,
            availability=availability,
            observation_is_fresh=observation_is_fresh,
            publish_evidence=self.ledger.append_once if project_route_captures else None,
            persist_budget=self.persist_budget,
            relations=relations if permits_observation is None else None,
            path_query=(
                (lambda requested: query_path(requested, goal=goal, seconds=seconds()))
                if permits_observation is None and query_path is not None
                else None
            ),
        )

    def current_pairs(self) -> tuple[tuple[AtomicClaim, VerificationFinding], ...]:
        return tuple(
            (claim, finding) for claim, finding, applies in self.current.values() if applies()
        )

    def refresh_obligations(self) -> None:
        revised: list[JsonValue] = [
            item.model_dump(mode="json")
            for host in self.assignment_hosts
            for item in host.refresh_obligations()
        ]
        if revised:
            self.trace.append("verification_obligations_revised", {"obligations": revised})

    def active_evidence_ids(self) -> frozenset[str]:
        return frozenset(
            item.evidence_id for item in self.ledger.active_for_case(self.case.case_id)
        )

    def record_question_result(self, result: QuestionInvestigationResult) -> None:
        self.latest_question_result = result
        self.epistemic.record_question_result(result)

    def permits_relation_source(self, observation: ObservationRecord) -> bool:
        if observation.request is None:
            return False
        try:
            ReadPermissionPolicy.for_task(self.case.task).check(self.case.task, observation.request)
        except (PermissionDenied, UnsupportedCapability, ContractViolation):
            return False
        return True

    def permits_general_source(self, observation: ObservationRecord) -> bool:
        return self.scope.observes(observation.device) and self.permits_relation_source(observation)

    def resolve_general_evidence(
        self, ref: str, field: str, *,
        strict_epochs: bool = False, require_delivery: bool = True,
    ) -> EvidenceRecord:
        record = self.ledger.get(ref)
        source = next((
            row for row in self.committed_observations
            if record is not None and row.observation_id == record.observation_id
        ), None)
        record, _ = resolve_evidence(
            self.case.case_id, field, ref, record, source, epochs=self.epochs,
            active=not self.ledger.invalidations(ref), strict_epochs=strict_epochs,
            permitted=self.permits_general_source,
            delivered=not require_delivery or ref in self.delivered_question_basis,
        )
        if (
            record.fact.get("kind") in ROUTE_PROJECTION_KINDS
            and (self.access is None or not self.access.projection_is_current(record))
        ):
            raise ReferenceIssue("EVIDENCE", "STALE", field, ref)
        if strict_epochs and not all((
            self.epochs.config_epoch, self.epochs.state_epoch,
            record.version.config_epoch, record.version.state_epoch,
        )):
            raise ReferenceIssue("EVIDENCE", "STALE", field, ref)
        return record

    def current_general_evidence(self, *, strict_epochs: bool = False) -> dict[str, EvidenceRecord]:
        """Current Evidence actually delivered to GDA, independent of the wire projection."""
        records = {}
        for ref in self.delivered_question_basis:
            try:
                records[ref] = self.resolve_general_evidence(
                    ref, "evidence_refs", strict_epochs=strict_epochs,
                )
            except ReferenceIssue:
                continue
        return records

    @staticmethod
    def _pre_policy_view_key(request: ReadRequest) -> tuple[str, str, str, str] | None:
        peer = request.args.get("peer")
        if (
            request.operation != READ_BGP_ROUTE
            or request.scope.table != "adj_rib_in_pre_policy"
            or not isinstance(peer, str)
            or not request.scope.afi_safi
        ):
            return None
        return request.device, request.scope.vrf or "default", request.scope.afi_safi, peer

    def pre_policy_view_status(
        self, *, permitted: Callable[[ObservationRecord], bool] | None = None,
    ) -> dict[tuple[str, str, str, str], str]:
        """Current capabilities derived from attested, committed view observations."""
        status = {}
        for row in self.committed_observations:
            if (
                row.request is None or (key := self._pre_policy_view_key(row.request)) is None
                or row.truncated or not (permitted or self.permits_relation_source)(row)
                or any(
                    expected is not None and row.payload.get(epoch) != expected
                    for epoch, expected in self.epochs.model_dump().items()
                )
            ):
                continue
            if row.normalization_error == "BGP_PRE_POLICY_VIEW_UNAVAILABLE":
                status[key] = "UNSUPPORTED"
            elif row.normalization_status == "READY":
                status[key] = "SUPPORTED"
        return status

    def network_view_capabilities(
        self, permitted: Callable[[ObservationRecord], bool] | None = None,
    ) -> list[dict[str, JsonValue]]:
        return [
            {
                "device": device, "operation": READ_BGP_ROUTE, "table": "adj_rib_in_pre_policy",
                "vrf": vrf, "afi_safi": family, "peer": peer, "status": status,
            }
            for (device, vrf, family, peer), status in list(
                self.pre_policy_view_status(permitted=permitted).items()
            )[-12:]
        ]

    def require_available_network_view(self, request: ReadRequest) -> None:
        if (
            (key := self._pre_policy_view_key(request)) is not None
            and self.pre_policy_view_status().get(key) == "UNSUPPORTED"
        ):
            raise UnsupportedCapability(
                "BGP_PRE_POLICY_VIEW_UNAVAILABLE: the current peer and family require "
                "inbound soft reconfiguration. Use an authorized post-policy view or compare "
                "the upstream advertised view with the local RIB and applicable configuration."
            )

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
        self,
        tx: DomainTransaction,
        evidence_refs: tuple[str, ...],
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

    def require_current_model_context(self) -> None:
        if self.store is None:
            return
        with self.store.transaction(write=False) as tx:
            if tx.get(self.case.case_id) != self.case:
                raise ContractViolation("MODEL_CASE_CONTEXT_CHANGED")
            self.require_current_read_context(tx, ())

    def load_skill(
        self,
        proposal: SkillLoadProposal,
        state: SkillSessionState,
        hypotheses: Collection[str],
        actor: str,
    ) -> str:
        if proposal.skill_id is not None:
            fb = state.load(
                proposal.skill_id,
                proposal.section,
                active_hypothesis_refs=sorted(hypotheses),
                remaining_case_loads=self.skill_state.max_load_calls - self.case_skill_loads,
            )
            if fb.status == "LOADED":
                self.case_skill_loads += 1
            self.trace.append(
                "skill_loaded",
                {
                    "actor": actor,
                    "skill_id": fb.skill_id,
                    "section_id": fb.section_id,
                    "status": fb.status,
                    "applicability_status": fb.applicability_status,
                    "knowledge_projection": (
                        KnowledgeProjection.capture(item).model_dump(mode="json")
                        if fb.status == "LOADED"
                        and (
                            item := next(
                                (
                                    item
                                    for item in reversed(state.historical_slices())
                                    if (item.skill_id, item.section_id)
                                    == (fb.skill_id, fb.section_id)
                                ),
                                None,
                            )
                        )
                        else None
                    ),
                    **state.metrics,
                },
            )
        else:
            assert proposal.query is not None
            fb = state.search(proposal.query)
            self.trace.append(
                "skill_discovered",
                {
                    "actor": actor,
                    "query": proposal.query,
                    "matches": len(fb.matching_skills),
                    **state.metrics,
                },
            )
        return fb.status

    def gda_read_gate_blocked(self, hypotheses: Sequence[HypothesisStateSummary]) -> bool:
        active_refs = _active_hypothesis_refs(hypotheses)
        if not self.gate_gda_reads_until_first_handoff or not active_refs:
            return False
        if _has_completed_verification_handoff(self.trace.events):
            return False
        return not _has_relevant_assessment(
            hypotheses,
            self.completed_assessments.values(),
            self.hypothesis_bindings,
        )

    def start(self) -> None:
        self.epistemic = EpistemicState(case_id=self.case.case_id)
        running = self.case.advance(CaseStatus.RUNNING)
        if self.store is not None:
            with self.store.transaction() as tx:
                try:
                    revision, persisted_budget = tx.budget(self.case.case_id, "VERIFICATION")
                except KeyError as exc:
                    raise ContractViolation("DIAGNOSIS_INITIAL_BUDGET_MISSING") from exc
                if revision != self.budget_revision or persisted_budget != self.budget:
                    raise ContractViolation("DIAGNOSIS_INITIAL_BUDGET_MISMATCH")
                tx.replace(running, self.case.revision)
                tx.append_inventory(self.case.case_id, self.inventory)
        self.case = running
