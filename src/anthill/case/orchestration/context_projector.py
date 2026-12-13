"""Project the case and model-visible diagnosis context."""

from collections.abc import Callable, Collection
from dataclasses import dataclass, field


from anthill.communication.messages import ScopingRequestPayload
from anthill.workbench.context_pack import build_context_pack, diagnosis_focus, with_investigation_view
from anthill.workbench.scoping import projected_handoff
from anthill.case.evidence_access import EvidenceAccess
from anthill.evidence.selection import context_material_visibility
from anthill.evidence.topology_sources import topology_source_lookup
from anthill.evidence.decision_basis import evidence_version
from anthill.host.availability import action_availability
from anthill.host.diagnosis_session import DiagnosisSession
from anthill.host.history_authority import require_shareable_report_wire
from anthill.host.report_authority import (
    assess_reports, pending_report_disclosable, report_disclosable,
)
from anthill.reasoning.reports import hypothesis_report_pin
from anthill.communication.delivery import delivered_report_refs
from anthill.evidence.references import ReferenceIssue
from anthill.topology.versions import topology_version
from anthill.reasoning.versions import canonical_ref
from anthill.workbench.cognition import cognition_view
from anthill.evidence.references import evidence_pin
from anthill.topology.versions import topology_ref
from anthill.contracts.context_pack import (
    ContextPack,
    EpistemicStateSummary,
)
from anthill.contracts.enums import (
    BudgetResource,
)
from anthill.contracts.errors import (
    ContractViolation,
    PermissionDenied,
)
from anthill.contracts.explanation import DiagnosisDecisionInput
from anthill.communication.messages import VerificationReport
from anthill.contracts.observations import ObservationRecord
from anthill.network.raw_outputs import MAX_CAPTURE_BYTES
from anthill.workbench.general import general_view, project_verification_reports
from anthill.workbench.projection import project_workbench
from anthill.contracts.scopes import InvestigationScope
from anthill.communication.messages import HandoffEnvelope
from anthill.contracts.scoping import (
    ScopingGoal,
    ScopingResult,
)
from anthill.evidence.ledger import InMemoryEvidenceLedger, source_observation_ids
from anthill.knowledge.skills import SkillSessionState
from anthill.network.gateway import GatekeepingReadGateway
from anthill.topology.query import TopologySelection, select_topology
from anthill.network.route_projection import ROUTE_PROJECTION_KINDS


@dataclass
class ScopingContext:
    result: ScopingResult | None = None
    handoff_authority: Callable[..., None] | None = None
    directed_reports: dict[str, Callable[[], dict | None]] = field(default_factory=dict)


@dataclass
class DiagnosisContextProjector:
    session: DiagnosisSession
    scoping: ScopingContext
    probe_gw: GatekeepingReadGateway
    general_scoping: ScopingResult | None = None
    model_snapshot: tuple[int, int, str] | None = None
    model_context: ContextPack | None = None

    def topology_sources(
        self, permitted: Callable[[ObservationRecord], bool] | None, role_access: EvidenceAccess | None,
    ) -> Callable[[str], str | None] | None:
        session = self.session
        access = session.access if permitted is None else role_access
        if access is not None:
            return access.topology_sources()
        if session.store is None:
            return None
        return topology_source_lookup(
            session.store, session.case, session.trace, session.epochs,
            allow_text=session.allow_model_raw_output and permitted is None,
            scan_limit=MAX_CAPTURE_BYTES
            if session.budget.limits.get(BudgetResource.ARCHIVE_SCAN_BYTES) is None
            else session.budget.limits[BudgetResource.ARCHIVE_SCAN_BYTES],
            permits_observation=permitted or session.permits_relation_source,
        )

    def structural_projection(
        self,
        *,
        permitted: Callable[[ObservationRecord], bool] | None = None,
        role_access: EvidenceAccess | None = None,
        devices: frozenset[str] | None = None,
        raw_material: Callable[[str], str | None] | None = None,
    ) -> TopologySelection:
        session = self.session
        inventories = ()
        if session.store is not None:
            with session.store.transaction(write=False) as tx:
                inventories = tx.inventories(session.case.case_id)
        return select_topology(
            topology=session.network_context,
            observations=session.committed_observations,
            ledger=session.ledger,
            epochs=session.epochs,
            capabilities=session.capabilities,
            inventories=inventories,
            permits=permitted or session.permits_relation_source,
            devices=session.readable_devices() if devices is None else devices & session.readable_devices(),
            known_devices=session.inventory.devices | session.case.task.denied_read_devices,
            invalidations=session.ledger.invalidations,
            raw_material=raw_material or self.topology_sources(permitted, role_access),
        )

    def current_epistemic(self) -> EpistemicStateSummary:
        summary = self.session.epistemic.summary()
        statuses = {
            node["ref"]: node["status"]
            for node in (self.cognition_graph(bounded=False) or {}).get("nodes", ())
            if node["kind"] == "hypothesis"
        }
        return EpistemicStateSummary(hypotheses=tuple(
            row.model_copy(update={
                "evidence_assessment": None if statuses.get(row.ref) == "UNASSESSED"
                else row.evidence_assessment,
            })
            for row in summary.hypotheses
        ))

    def supervisor_pack(self) -> ContextPack:
        return self.pack().model_copy(update={"cognition_graph": self.cognition_graph(recall_index=True)})

    def cognition_material(self, ref: str, field: str, *, delivered: bool = False) -> str:
        session = self.session
        if topology_ref(ref):
            basis = self.structural_projection().citation_basis().get(canonical_ref(ref))
            if basis is None:
                raise ReferenceIssue("STRUCTURE", "NOT_CURRENT_OR_DELIVERED", field, ref)
            stamp = topology_version(basis)
            if delivered:
                session.bind_cognition_version(ref, field, stamp, "STRUCTURE")
            return stamp
        if ref.startswith("receipt:"):
            if session.access is None:
                raise ReferenceIssue("EVIDENCE_RECEIPT", "OUTSIDE_SCOPE", field, ref)
            if delivered and not session.access.confirmed_stdout_receipt(ref):
                raise ReferenceIssue("EVIDENCE_RECEIPT", "NOT_DELIVERED", field, ref)
            observation = session.access.topology_raw_observation(ref)
            if observation is None or not any(
                row.observation_id == observation and session.permits_relation_source(row)
                for row in session.committed_observations
            ):
                raise ReferenceIssue("EVIDENCE_RECEIPT", "STALE", field, ref)
            return ref
        if ref.startswith("span:"):
            if session.access is None:
                raise ReferenceIssue("EVIDENCE_SPAN", "OUTSIDE_SCOPE", field, ref)
            _, source = session.access.resolve_span(ref, field, delivered=delivered)
            if not session.permits_relation_source(source):
                raise ReferenceIssue("EVIDENCE_SPAN", "OUTSIDE_SCOPE", field, ref)
            return ref
        # Resolve authority first. A raw-cli record locates a capture, and can never
        # itself pin an excerpt in the cognition graph.
        candidate = session.ledger.get(ref)
        raw = candidate is not None and candidate.fact.get("kind") == "raw_cli"
        row = session.resolve_general_evidence(ref, field, require_delivery=delivered and not raw)
        if raw:
            if session.access is not None:
                raise session.access.raw_cognition_issue(row.observation_id, field, ref, delivered=delivered)
            raise ReferenceIssue("EVIDENCE", "QUOTE_REQUIRED", field, ref)
        return evidence_pin(row)

    def hypothesis_report(self, ref, subject, directional):
        session = self.session
        report = next((row for row in session.completed_reports.values() if row.report_ref == ref), None)
        if report is not None and not self.can_disclose_report(report):
            report = None
        return hypothesis_report_pin(
            report, ref, subject, case_id=session.case.case_id, state=session.epistemic,
            scope_revision=session.scope.revision, task_revision=session.case.task.revision,
            material=self.cognition_material,
            delivered=ref in delivered_report_refs(session.trace.events), directional=directional,
        )

    def can_disclose_report(self, report: VerificationReport) -> bool:
        return report_disclosable(self.session, report, self.cognition_material)

    def authorize_report_wire(self, payload: dict, results: tuple[dict, ...]) -> None:
        require_shareable_report_wire(self.session, self.cognition_material, payload, results)

    def cognition_graph(
        self, *, bounded: bool = True, recall_index: bool = False,
    ) -> dict | None:
        if not self.session.epistemic.has_cognition:
            return None
        return cognition_view(
            self.session.epistemic, self.cognition_material, bounded=bounded,
            resolve_report=self.hypothesis_report, recall_index=recall_index,
        )

    def pack(
        self,
        goal: ScopingGoal | ScopingRequestPayload | None = None,
        *,
        relation_refs: tuple[str, ...] = (),
        acquired_topology: Collection[str] = (),
        for_handoff: bool = False,
        evidence_refs: tuple[str, ...] = (),
        skills: SkillSessionState | None = None,
        role_access: EvidenceAccess | None = None,
        take_skill_feedback: bool = False,
        scope: InvestigationScope | None = None,
        permitted: Callable[[ObservationRecord], bool] | None = None,
        scoped_read_operations: dict[str, list[str]] | None = None,
        scoped_devices: frozenset[str] | None = None,
    ) -> ContextPack:
        session = self.session
        directed = isinstance(goal, ScopingRequestPayload)
        devices = goal.focus_devices if directed else goal.boundary_devices if goal else ()
        state = self.current_epistemic() if goal is None else EpistemicStateSummary()
        permits_source = permitted or session.permits_relation_source
        observations = tuple(row for row in session.committed_observations if permits_source(row))
        scoped_observations = {row.observation_id: row for row in observations}
        allowed_observations = scoped_observations.keys()
        handoff = self.scoping.result if goal is None else None
        if handoff is not None and (
            handoff.goal is None
            or any(not session.case.task.can_read(device) for device in handoff.goal.boundary_devices)
            or not set(handoff.observation_refs) <= allowed_observations
            or not session.allow_model_raw_output and bool(
                handoff.span_refs or handoff.scoping_raw_coverage
            )
        ):
            handoff = None
        access = role_access if goal else session.access
        active = session.ledger.active_for_case(session.case.case_id)
        active_ids = {row.evidence_id for row in active}
        ledger = session.ledger
        if (
            permitted is not None
            or len(observations) != len(session.committed_observations)
            or any(row.fact.get("kind") in ROUTE_PROJECTION_KINDS for row in active)
        ):
            ledger = InMemoryEvidenceLedger()
            for row in active:
                if (
                    source_observation_ids((row,)) <= allowed_observations
                    and (row.fact.get("kind") not in ROUTE_PROJECTION_KINDS
                         or access is not None and access.projection_is_current(row))
                ):
                    ledger.append_once(row)
        topology_sources = self.topology_sources(permitted, role_access)
        projection = self.structural_projection(
            permitted=permitted, role_access=role_access,
            devices=scoped_devices if scoped_devices is not None else (
                scope.observation_targets if scope is not None else None
            ),
            raw_material=topology_sources,
        )
        state_skills = skills or session.skill_state
        skill_catalog, omitted_skills = state_skills.catalog(
            protocol_domains=session.scope.protocol_domains,
        )
        knowledge_slices, omitted_knowledge_slices = state_skills.slices(
            active_hypotheses=() if goal else session.known_hypotheses,
            applicable_domains=session.scope.protocol_domains if goal else None,
            for_model=True,
        )
        context_material_visible = context_material_visibility(
            ledger, active_ids, session.epochs, scoped_observations, topology_sources,
        )

        boundary = scoped_devices if scoped_devices is not None else (
            {name.upper() for name in devices} if goal else set()
        )
        focus = diagnosis_focus(
            session.case, session.scope, state, goal=goal, handoff=handoff,
            relation_refs=relation_refs, evidence_refs=evidence_refs,
            active_ids=active_ids, ledger=ledger,
        )
        feedback = session.read_feedback
        if feedback is not None and feedback.observation_id not in allowed_observations:
            feedback = None
        if feedback is not None and access is not None:
            feedback = feedback.model_copy(
                update={
                    "archived_stdout": access.archived_stdout_hint(
                        feedback.observation_id
                    ),
                }
            )
        result = build_context_pack(
            case=session.case,
            scope=scope or session.scope,
            network_view=session.network_context,
            ledger=ledger,
            capabilities=session.capabilities,
            budget=session.budget,
            budget_stage="VERIFICATION",
            scoped_operations=(
                frozenset(op for operations in (scoped_read_operations or {}).values() for op in operations)
                if goal is not None else None
            ),
            epochs=session.epochs,
            read_feedback=feedback,
            observations=observations,
            relation_projection=projection,
            focus_handoff=for_handoff or handoff is not None,
            research_topology=(
                (isinstance(goal, ScopingGoal) or handoff is not None) and session.wide_initial_topology
            ),
            acquired_topology=acquired_topology,
            show_reference_associations=True,
            prioritize_connection_ports=isinstance(goal, ScopingGoal),
            permitted_context_material=context_material_visible,
            skill_catalog=skill_catalog,
            omitted_skills=omitted_skills,
            knowledge_slices=knowledge_slices,
            omitted_knowledge_slices=omitted_knowledge_slices,
            skill_feedback=(
                state_skills.take_feedback() if goal is None or take_skill_feedback else None
            ),
            retained_spans=access.spans() if access else (),
            focus=focus,
        )
        result = with_investigation_view(
            result, task=session.case.task, scope=scope or session.scope, limit=focus.max_items,
            readable=session.readable_devices(), inventory=session.inventory,
            per_device_platform=self.probe_gw.device_platforms, supported=self.probe_gw.supported_operations,
            network_views=session.network_view_capabilities(permitted),
            boundary=boundary if goal is not None else None, devices=devices,
            scoped_read_operations=scoped_read_operations,
        )
        if handoff is not None:
            handoff = projected_handoff(
                handoff, result=result, projection=projection, topology=session.network_context,
                has_capture=lambda oid: access is not None and access.archived_stdout_hint(
                    oid, include_incomplete=True,
                ) is not None,
            )
        return result.model_copy(
            update={
                "epistemic_state": state,
                "scoping_result": handoff,
                "evidence_access_options": (
                    {
                        "available": True,
                        "raw_text_authorized": session.allow_model_raw_output,
                        "remaining": access.remaining(),
                        "query_topology": True,
                        **({"recall": True} if goal is None and access.recall_rows else {}),
                    }
                    if access
                    else {}
                ),
            }
        )

    def decision_input(self, context: ContextPack) -> DiagnosisDecisionInput:
        session = self.session
        return DiagnosisDecisionInput(
            case_id=session.case.case_id,
            case_revision=session.case.revision,
            scope_revision=context.investigation_scope.revision,
            evidence_version=evidence_version(
                session.epochs, session.ledger.active_for_case(session.case.case_id)
            ),
            budget_used={key.value: value for key, value in session.budget.used.items()},
            budget_limits={key.value: value for key, value in session.budget.limits.items()},
            constraints=tuple(sorted(session.case.task.excluded_fault_targets)),
        )

    def initial_handoff(self) -> HandoffEnvelope | None:
        session = self.session
        result = self.scoping.result
        authorize = self.scoping.handoff_authority
        if not (result and result.communication_ref and authorize and session.store and session.general_endpoint):
            return None
        with session.store.transaction(write=False) as tx:
            envelope = tx.communication(session.case.case_id, result.communication_ref,
                                        receiver=session.general_endpoint)
        if not isinstance(envelope, HandoffEnvelope):
            return None
        try:
            authorize(envelope)
        except (ContractViolation, PermissionDenied):
            return None
        return envelope

    def model_input(self, context: ContextPack) -> dict:
        session = self.session
        self.model_context = context
        self.general_scoping = context.scoping_result
        if context.read_feedback is not None:
            session.trace.append(
                "diagnosis_read_context",
                {
                    "case_revision": session.case.revision,
                    "observation_id": context.read_feedback.observation_id,
                    "visible_evidence_refs": [
                        row.evidence_id
                        for row in context.evidence_summary
                        if row.observation_id == context.read_feedback.observation_id
                    ],
                },
            )
        self.model_snapshot = (
            session.case.revision,
            context.investigation_scope.revision,
            self.decision_input(context).evidence_version,
        )
        directed = [row for load in self.scoping.directed_reports.values() if (row := load()) is not None]
        initial = self.scoping.result
        envelope = self.initial_handoff()
        handoff_status = None
        if initial is not None:
            if envelope is None:
                handoff_status = "DISCLOSURE_UNAVAILABLE" if initial.communication_ref else "NO_ACCEPTED_HANDOFF"
            elif initial.handoff_admission_partial:
                handoff_status = "PARTIAL_ADMISSION"
        view = general_view(
            context, directed=directed, envelope=envelope, handoff_status=handoff_status,
            topology_basis=self.structural_projection().citation_basis(),
            delivered_versions=session.delivered_cognition_versions, output=session.case.task.output_spec,
        )
        delivered = delivered_report_refs(session.trace.events)
        reports = tuple(session.completed_reports.values())
        confirmed = {row.report_ref: row for row in reports if row.report_ref in delivered}

        def disclose(ref: str) -> VerificationReport | None:
            report = confirmed[ref]
            return report if self.can_disclose_report(report) else None

        project_verification_reports(
            view, hypotheses=session.epistemic.hypothesis_refs if context.epistemic_state.hypotheses else (),
            delivered=delivered, report_refs=tuple(confirmed), disclose=disclose,
            pending_reports=(
                row for row in reversed(reports)
                if row.report_ref not in delivered and pending_report_disclosable(session, row, self.cognition_material)
            ),
            assess=lambda ref, failures, current: assess_reports(
                session, ref, self.cognition_material, failures=failures, current_refs=current,
            ),
        )
        view["action_availability"] = action_availability(session, self.probe_gw, context)
        return project_workbench(view)
