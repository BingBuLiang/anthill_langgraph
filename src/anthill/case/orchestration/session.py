"""Mutable state and persistence shared by the diagnosis collaborators."""

from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from time import monotonic
from typing import Protocol

from pydantic import JsonValue

from anthill.contracts.communication import CommunicationAction, communication_message_id
from anthill.diagnosis.agents.turns import RoleSession
from anthill.case.budget import BudgetLedger
from anthill.case.diagnosis_trace import DiagnosisTrace
from anthill.case.epistemic_history import KnowledgeProjection
from anthill.case.evidence_access import EvidenceAccess, ROLE_RAW_TURN_BYTES, coverage_principal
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
from anthill.case.policies.fault_targets import fault_search_targets
from anthill.case.policies.permissions import ReadPermissionPolicy
from anthill.case.references import ReferenceIssue, bind_delivered_version, resolve_evidence
from anthill.case.sqlite_store import DomainTransaction, SQLiteDomainStore
from anthill.contracts.communication import AgentEndpoint, AgentRole, CommunicationSourceProof, RequestEnvelope
from anthill.contracts.case import CaseRecord
from anthill.contracts.context_pack import (
    ContextEpochs,
    ReadFeedback,
)
from anthill.contracts.diagnosis import (
    CliReadProposal,
    DiagnosisReadProposal,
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
from anthill.contracts.goals import (
    VerificationReport,
)
from anthill.contracts.network import ReadRequest
from anthill.contracts.observations import ObservationRecord, OutputStream
from anthill.contracts.paths import PathQuery, PathResult
from anthill.contracts.scopes import InvestigationScope, ScopeReadiness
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


class _QueryPath(Protocol):
    def __call__(
        self,
        requested: PathQuery,
        *,
        seconds: float,
    ) -> PathResult: ...


@dataclass
class DiagnosisSession:
    case: CaseRecord
    scope: InvestigationScope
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
    read_deadline: float | None
    single_read_timeout: int
    model_seconds: Callable[[], float | None]
    allow_model_raw_output: bool
    validate_read_request: Callable[[ReadRequest], None]
    roles: dict[str, RoleSession] = field(default_factory=lambda: {
        role: RoleSession() for role in ("diagnosis.scoping", "diagnosis.general", "diagnosis.verifier")
    })
    epistemic: EpistemicState = field(init=False)
    general_endpoint: AgentEndpoint | None = None
    wide_initial_topology: bool = False
    budget_revision: int = 0
    case_skill_loads: int = 0
    access: EvidenceAccess | None = None
    known_hypotheses: set[str] = field(default_factory=set)
    assignment_hosts: list[VerificationHost] = field(default_factory=list)
    committed_observations: list[ObservationRecord] = field(default_factory=list)
    archive_failed: bool = False
    decision_conflict: bool = False
    read_feedback: ReadFeedback | None = None
    uncommitted_read: ReadFeedback | None = None
    pending_read: tuple[DiagnosisReadProposal, AdmittedDiagnosisRead] | None = None
    pending_cli_read: tuple[CliReadProposal, AdmittedDiagnosisRead] | None = None
    pending_skill_load: SkillLoadProposal | None = None
    pending_access: tuple[EvidenceAction, tuple[str, str] | None] | None = None
    general_source_proofs: list[CommunicationSourceProof] = field(default_factory=list)
    general_source_gap: bool = False
    general_disclosures: list[Callable] = field(default_factory=list)
    delivered_material_refs: set[str] = field(default_factory=set)
    verification_cue_warnings: list[dict[str, JsonValue]] = field(default_factory=list)
    delivered_cognition_versions: dict[str, set[int | str]] = field(default_factory=dict)
    request_cognition_versions: dict[str, set[int | str]] = field(default_factory=dict)
    verification_handoff_windows: dict[tuple[str, int, int | None], str] = field(
        default_factory=dict
    )
    # Fresh observe captures Host must pin on the next workbench. Not a Pool query queue.
    observe_window_pins: list[str] = field(default_factory=list)
    completed_reports: dict[str, VerificationReport] = field(default_factory=dict)
    principal_coverage: dict[str, dict] = field(default_factory=dict)

    def hard_stop(self) -> str | None:
        if self.archive_failed:
            return "RAW_OUTPUT_ARCHIVE_FAILED"
        if all(
            self.budget.remaining(resource) == 0
            for resource in (
                BudgetResource.NETWORK_READ,
                BudgetResource.SCOPE_PIVOT,
                BudgetResource.EVIDENCE_ACCESS,
            )
        ):
            return "INVESTIGATION_BUDGET_EXHAUSTED"
        return None

    def read_seconds(self) -> float:
        remaining = (
            self.single_read_timeout if self.read_deadline is None
            else self.read_deadline - monotonic()
        )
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
        *,
        access_budget: BudgetLedger | None = None,
        raw_role: str = "general",
        raw_turn_bytes: int | None = None,
        permits_observation: Callable[[ObservationRecord], bool] | None = None,
        permits_raw: Callable[[ObservationRecord, OutputStream], bool] | None = None,
        availability: Callable[[BudgetResource], int | float | None] | None = None,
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
            role_windows=self.roles[f"diagnosis.{raw_role}"].windows,
            principal_confirmed_coverage=self.principal_coverage.setdefault(
                coverage_principal(actor), {},
            ),
            relations=relations if permits_observation is None else None,
            path_query=(
                (lambda requested: query_path(requested, seconds=seconds()))
                if permits_observation is None and query_path is not None
                else None
            ),
        )


    def active_evidence_ids(self) -> frozenset[str]:
        return frozenset(
            item.evidence_id for item in self.ledger.active_for_case(self.case.case_id)
        )

    def readable_devices(self) -> frozenset[str]:
        task = self.case.task
        return self.inventory.devices & (task.readable_devices - task.denied_read_devices)

    def delegation_authority(self) -> InvestigationScope:
        """Resolve the root authority for a child grant without changing focus."""
        devices = self.readable_devices()
        if self.scope.targets or not devices:
            return self.scope
        return self.scope.model_copy(update={
            "observation_targets": devices,
            "fault_search_targets": fault_search_targets(self.case.task, devices),
            "frontier_targets": self.scope.frontier_targets - devices,
            "readiness": ScopeReadiness.READY,
            "readiness_detail": "",
        })

    def permits_relation_source(self, observation: ObservationRecord) -> bool:
        if (
            observation.case_id != self.case.case_id or observation.request is None
            or not observation.matches_request(observation.request)
        ):
            return False
        try:
            ReadPermissionPolicy.for_task(self.case.task).check(self.case.task, observation.request)
            self.validate_read_request(observation.request)
        except (PermissionDenied, UnsupportedCapability, ContractViolation):
            return False
        return True

    def bind_cognition_version(self, ref: str, field: str, version: int | str, kind: str) -> str:
        return bind_delivered_version(
            ref, field, current=version, delivered=self.delivered_cognition_versions,
            request=self.request_cognition_versions, kind=kind,
        )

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
            permitted=self.permits_relation_source,
            delivered=not require_delivery or ref in self.delivered_material_refs,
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
        for ref in self.delivered_material_refs:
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
                        if tx.scope(stored.case_id) == self.scope:
                            self.network_context = tx.topology(stored.case_id)
                    self.decision_conflict = False
                for event in tx.case_invalidations(self.case.case_id):
                    if self.ledger.get(event.evidence_id) is not None:
                        self.ledger.record_invalidation(event)

    def require_current_read_context(
        self,
        tx: DomainTransaction,
        evidence_refs: tuple[str, ...],
    ) -> None:
        if tx.scope(self.case.case_id) != self.scope:
            raise ContractViolation("DIAGNOSIS_READ_SCOPE_CHANGED")
        if tx.topology(self.case.case_id) != self.network_context:
            raise ContractViolation("TOPOLOGY_CONTEXT_CHANGED")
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
                    "suggested_skills": [item.skill_id for item in fb.suggested_skills],
                    "reused_result": fb.reused_result,
                    **state.metrics,
                },
            )
        return fb.status

    @property
    def general_actor(self) -> str:
        return f"diagnosis.general:{self.case.case_id}"

    def accepted_request(self, action: CommunicationAction, role: AgentRole) -> RequestEnvelope:
        if self.general_endpoint is None or self.store is None:
            raise ContractViolation("REQUEST_AUTHORITY_UNAVAILABLE")
        ref = communication_message_id("REQUEST", self.case.case_id, self.general_endpoint, action)
        with self.store.transaction(write=False) as tx:
            self.require_current_read_context(tx, ())
            message = tx.communication(self.case.case_id, ref, receiver=AgentEndpoint(role=role))
        if (not isinstance(message, RequestEnvelope) or message.sender != self.general_endpoint
                or message.case_revision != self.case.revision or message.scope_revision != self.scope.revision):
            raise ContractViolation("REQUEST_NOT_COMMITTED")
        return message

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
