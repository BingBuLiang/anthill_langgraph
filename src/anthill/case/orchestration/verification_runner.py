"""Authorize verification work and bind each assignment’s host callbacks."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from ipaddress import ip_address
from json import dumps
from re import Match, sub
from sqlite3 import Error as SQLiteError
from time import monotonic
from typing import Literal, cast


from anthill.case.assembly import AssembleDelegation, Assembly
from anthill.case.context_pack import build_context_pack
from anthill.case.epistemic_history import EpistemicCommit, KnowledgeProjection
from anthill.case.evidence_access import ACCESS_RESOURCES, EvidenceAccess
from anthill.case.orchestration.context_projector import (
    DiagnosisContextProjector,
    require_shareable_report_wire,
)
from anthill.case.orchestration.diagnosis_read import (
    admit_cli_read,
    admit_diagnosis_read,
    bind_read_hypotheses,
    diagnosis_read_key,
    diagnosis_read_request,
)
from anthill.case.orchestration.history_authority import bind_disclosed_sources, combine_source_proofs
from anthill.case.orchestration.progress import ProgressAndStallTracker
from anthill.case.orchestration.read_coordinator import (
    DiagnosisReadCoordinator,
)
from anthill.case.orchestration.scoping_runner import ScopingRunner
from anthill.case.orchestration.session import DiagnosisSession
from anthill.case.orchestration.verification_host import (
    VerificationHost,
)
from anthill.case.orchestration.verification_material import capture_is_exact
from anthill.case.orchestration.verification_admission import observation_grant_target, observation_target
from anthill.case.orchestration.cognition import (
    cognition_view, commit_cognition, evidence_pin, note_cognition_delivery,
    topology_ref,
)
from anthill.case.orchestration.report_admission import (
    applicable_reports,
    committed_report,
    report_ref,
    require_report_disclosure_sources,
    report_wire,
)
from anthill.contracts.communication import (
    AgentEndpoint, CommunicationAction, CommunicationSourceProof, ReportEnvelope, RequestEnvelope,
    VerificationReportPayload, VerificationRequestPayload, communication_message_id, root_task_ref,
)
from anthill.contracts.cognition import BoundRef, ClaimEvaluation, Producer, Relation, SubmitClaims
from anthill.case.references import (
    topology_version,
    present_topology_versions,
    note_topology_delivery,
    ReferenceIssue, bind_delivered_version, canonical_ref, resolve_evidence,
)
from anthill.case.sqlite_store import DomainTransaction
from anthill.contracts.context_pack import (
    ContextEpochs,
    ContextPack,
    ContextPackFocus,
    EpochMatch,
    KnowledgeSlice,
    ReadFeedback,
)
from anthill.contracts.enums import (
    BudgetResource,
    CaseStatus,
    ObservationStatus,
)
from anthill.contracts.errors import (
    DomainError,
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
from anthill.contracts.goals import (
    ReportVerification,
    InspectEvidenceAction,
    LoadSkillAction,
    ReadCliAction,
    ReadNetworkAction,
    VerificationGoal,
    VerificationGoalProposal,
    VerificationReferenceIssue,
    VerificationReport,
)
from anthill.contracts.network import READ_CLI, ReadRequest
from anthill.contracts.observations import ObservationRecord, OutputStream, observation_fresh
from anthill.contracts.paths import PathQuery, PathResult
from anthill.contracts.scopes import InvestigationTarget
from anthill.diagnosis.agents.native_tools import project_topology_material
from anthill.diagnosis.agents.structured import StructuredModel
from anthill.diagnosis.general_diagnosis.supervisor import (
    DiagnosisTurn,
)
from anthill.diagnosis.hypothesis_verification import HypothesisVerificationAgent
from anthill.diagnosis.hypothesis_verification.planner import ModelVerificationPlanner
from anthill.diagnosis.hypothesis_verification.tool import (
    VerificationWork,
)
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.evidence.observations import InMemoryObservationStore
from anthill.knowledge.skills import SkillSessionState
from anthill.network.capabilities import (
    READ_BGP_ROUTE,
)
from anthill.network.gateway import GatekeepingReadGateway
from anthill.network.path_reconstruction import reconstruct_path
from anthill.network.topology_query import TopologySelection
from anthill.network.route_projection import ROUTE_PROJECTION_KINDS

def _goal_reference_issue(
    goal: VerificationGoal,
    context: ContextPack,
    goal_ids: set[str],
    delivered_evidence: Mapping[str, EvidenceRecord],
) -> VerificationReferenceIssue | None:
    active_evidence = {
        item.evidence_id: item.subject_key
        for item in context.evidence_summary
        if item.active and item.epoch_match is EpochMatch.MATCH
    }
    active_evidence.update({ref: row.subject_key for ref, row in delivered_evidence.items()})
    for field, requested, allowed, source in (
        ("case_id", (goal.case_id,), {context.case_id}, "context_pack.case_id"),
        (
            "requested_scope_ref",
            (goal.requested_scope_ref,),
            {context.investigation_scope.scope_id},
            "context_pack.investigation_scope.scope_id",
        ),
        (
            "hypothesis_refs",
            goal.hypothesis_refs,
            {item.ref for item in context.epistemic_state.hypotheses},
            "new or committed hypotheses",
        ),
        (
            "evidence_refs",
            goal.evidence_refs,
            delivered_evidence.keys(),
            "applicable Evidence delivered to GDA",
        ),
        (
            "object_refs",
            goal.object_refs,
            set(active_evidence.values()),
            "subject_key of applicable Evidence in the assignment context or delivered to GDA",
        ),
        (
            "parent_goal_ref",
            (goal.parent_goal_ref,) if goal.parent_goal_ref else (),
            goal_ids,
            "previously issued goals for this Case",
        ),
    ):
        if invalid := tuple(sorted(set(requested) - allowed)):
            return VerificationReferenceIssue(
                field=f"goal.{field}",
                code="INVALID_GOAL_REFERENCE",
                invalid_refs=invalid,
                reference_source=source,
            )
    return None


@dataclass
class VerificationRunner:
    session: DiagnosisSession
    progress: ProgressAndStallTracker
    read_coordinator: DiagnosisReadCoordinator
    model: StructuredModel
    assemble: AssembleDelegation[VerificationHost]
    probe_gw: GatekeepingReadGateway
    max_rounds: int | None
    projector: DiagnosisContextProjector
    scoping_runner: ScopingRunner | None = None
    def approved_focus(self, call: VerificationGoalProposal) -> tuple[InvestigationTarget, ...]:
        session = self.session
        authority = session.delegation_authority()
        selected = []
        for index, focus in enumerate(call.targets):
            focus = focus.model_copy(update={"device": focus.device.upper()})
            device_hint = focus == InvestigationTarget(device=focus.device)
            admitted = session.case.task.can_read(focus.device) and (
                authority.observes(focus.device) if device_hint else authority.admits(focus)
            )
            if admitted and focus.peer is not None:
                try:
                    ip_address(focus.peer)
                except ValueError:
                    admitted = False
            if admitted:
                if focus not in selected:
                    selected.append(focus)
                continue
            session.verification_cue_warnings.append({
                "code": "FOCUS_NOT_ADOPTED", "field_path": f"focus_devices[{index}]",
                "next_step": "Use an authorized starting point in the current parent scope.",
            })
        return tuple(selected)

    def warn_cue(self, index: int) -> None:
        self.session.verification_cue_warnings.append({
            "code": "REFERENCE_CUE_UNAVAILABLE",
            "field_path": f"reference_cues[{index}]",
            "next_step": "Use an available capture_ref from the authorized Evidence Pool inventory.",
        })

    def locate_cues(
        self, cues: tuple[str, ...], targets: tuple[InvestigationTarget, ...],
    ) -> tuple[str, ...]:
        session = self.session
        now = datetime.now(UTC)
        captures = {row.observation_id: row for row in session.committed_observations}
        accepted = []
        for ref in cues:
            row = captures.get(ref)
            request = row.request if row is not None else None
            if (
                row is None or request is None or not observation_fresh(row, now)
                or session.access is None
                or not session.access.archived_stdout_hint(ref, include_incomplete=True)
            ):
                continue
            target = observation_target(request)
            if InvestigationTarget(device=request.device) in targets or (
                target is not None and capture_is_exact(row) and any(
                    observation_grant_target(request.operation, item).matches_exactly(target)
                    for item in targets
                )
            ):
                accepted.append(ref)
        return tuple(dict.fromkeys(accepted))

    def authorize(
        self, turn: DiagnosisTurn, goal: VerificationGoal, call: VerificationGoalProposal,
        origin: CommunicationAction,
    ) -> VerificationWork | VerificationReport:
        session = self.session
        context = self.projector.pack()
        def blocked(
            stop: str,
            reason: str,
            issue: VerificationReferenceIssue | None = None,
        ) -> VerificationReport:
            report = VerificationReport(
                case_id=session.case.case_id,
                goal_id=goal.goal_id,
                assignment_ref=f"unissued:{goal.goal_id}",
                execution_outcome="BLOCKED",
                answer=stop,
                goal_question=goal.question,
                stop_reason=stop,
                rounds=0,
                decision_impact=goal.expected_decision_impact,
                reason_codes=(stop,),
                unresolved_conditions=(reason,),
                reference_issues=(issue,) if issue else (),
            )
            session.trace.record("verification_report", report)
            self.progress.record_progress(outcome=stop)
            return report

        if tuple(pin.ref for pin in goal.hypothesis_bindings) != goal.hypothesis_refs or any(
            (row := session.epistemic.hypothesis(pin.ref)) is None or row.snapshot_version != pin.version
            for pin in goal.hypothesis_bindings
        ):
            return blocked(
                "STALE_VERIFICATION_HYPOTHESIS",
                "Retrieve the current hypothesis and retry with its version_ref.",
            )
        if goal.verification_scope == "FULL_MECHANISM":
            subject = next((
                row for row in context.epistemic_state.hypotheses
                if goal.hypothesis_refs == (row.ref,) and row.mechanism
            ), None)
            if subject is None:
                return blocked(
                    "FULL_MECHANISM_SUBJECT_REQUIRED",
                    "Assign one current hypothesis for full mechanism verification.",
                )
            snapshot = session.epistemic.hypothesis(subject.ref)
            assert snapshot is not None
            goal = goal.model_copy(update={
                "mechanism_version": snapshot.mechanism_version,
                "mechanism_fault_targets": tuple(snapshot.fault_targets),
                "mechanism_subject": subject.ref,
                "mechanism_statement": subject.mechanism,
            })
            call = call.model_copy(update={"question": goal.proposition})

        issue = _goal_reference_issue(
            goal, context, session.goal_ids,
            session.current_general_evidence(strict_epochs=True),
        )
        if issue is not None:
            return blocked("INVALID_REFERENCE", f"Invalid reference in {issue.field}", issue)
        if goal.goal_id in session.goal_ids:
            return blocked(
                "INVALID_REFERENCE",
                "Goal ID already issued",
                VerificationReferenceIssue(
                    field="goal.goal_id",
                    code="DUPLICATE_GOAL_ID",
                    invalid_refs=(goal.goal_id,),
                    reference_source="provide a new goal ID for the current Case",
                ),
            )
        try:
            authority = session.delegation_authority()
            targets = tuple(
                target for target in (
                    authority.targets or tuple(
                        InvestigationTarget(device=device) for device in sorted(authority.observation_targets)
                    )
                ) if session.case.task.can_read(target.device)
            )
            if not targets:
                return blocked("NO_AUTHORIZED_VERIFICATION_PATH",
                               "No authorized investigation target in the current parent scope.")
            goal = goal.model_copy(update={"reference_cues": self.locate_cues(call.reference_cues, targets)})
            assembly = self.assemble(authority, goal, targets, session.budget)
        except UnsupportedCapability as exc:
            return blocked("UNSUPPORTED", str(exc))
        except BudgetExceeded as exc:
            return blocked("BUDGET_EXCEEDED", str(exc))
        except (ContractViolation, PermissionDenied) as exc:
            return blocked("ASSIGNMENT_REJECTED", str(exc))
        if session.general_endpoint is None or session.store is None:
            assembly.host.cancel_unstarted(assembly.assignment)
            return blocked("ASSIGNMENT_REJECTED", "Verification requires registered durable endpoints.")
        request = RequestEnvelope(
            message_id=communication_message_id("REQUEST", session.case.case_id, session.general_endpoint, origin),
            sender=session.general_endpoint,
            receiver=AgentEndpoint(role="diagnosis.verifier", execution_ref=assembly.assignment.assignment_ref),
            case_ref=session.case.case_id, task_ref=root_task_ref(session.case.case_id, session.case.task.revision),
            case_revision=session.case.revision, scope_revision=session.scope.revision,
            payload=VerificationRequestPayload(**goal.model_dump()),
        )
        assignment_session = _VerificationAssignmentSession(
            self, assembly, goal, context, self.approved_focus(call), request=request,
        )
        try:
            work = assignment_session.create_work()
            path = assignment_session.executable_path()
        except Exception:
            assembly.host.cancel_unstarted(assembly.assignment)
            raise
        allowed = set(assignment_session.reference_cues())
        for index, ref in enumerate(call.reference_cues):
            if ref not in allowed:
                self.warn_cue(index)
        if not path:
            assembly.host.cancel_unstarted(assembly.assignment)
            return blocked(
                "NO_AUTHORIZED_VERIFICATION_PATH",
                "No current Assignment material or executable reads. Select authorized sources "
                "or select a readable starting point within the current scope.",
            )

        try:
            request_sources = combine_source_proofs(tuple(
                session.general_source_proofs
            )) if session.general_source_proofs and not session.general_source_gap else None
        except (DomainError, AttributeError, KeyError, ValueError) as exc:
            request_sources = None
            session.trace.append("verification_request_source_unresolved", {
                "goal_id": goal.goal_id, "failure_type": type(exc).__name__,
                "reason": str(exc).partition(":")[0] if isinstance(exc, DomainError) else "UNPROVEN",
            })
        budget_revision = session.budget_revision

        def persist_assignment(tx: DomainTransaction) -> None:
            session.require_current_read_context(tx, ())
            tx.append_communication(request, action=origin)
            session.persist_budget(tx)

        try:
            session.trace.append(
                "verification_assignment",
                assembly.assignment.model_dump(mode="json"),
                commit=persist_assignment, communication_ref=request.message_id,
                communication_sources=(request_sources.model_dump(mode="json") if request_sources else None),
            )
        except Exception:
            session.budget_revision = budget_revision
            assembly.host.cancel_unstarted(assembly.assignment)
            raise
        session.goal_ids.add(goal.goal_id)
        session.assignment_hosts.append(assembly.host)
        return work

    async def execute_verification(
        self,
        action: object,
    ) -> VerificationReport:
        session = self.session
        session.verification_cue_warnings.clear()
        turn = session.approved_turn
        if turn is None or turn.action != action or turn.verification_goal is None:
            raise ContractViolation("VERIFICATION_TURN_NOT_COMMITTED")
        if session.store is not None:
            with session.store.transaction(write=False) as tx:
                events = tx.diagnosis_events(session.case.case_id)
                session.require_current_read_context(tx, ())
        else:
            events = tuple(session.trace.events)
        accepted = next(
            (event["payload"] for event in reversed(events) if event["kind"] == "diagnosis_turn"),
            {},
        )
        goal_id = accepted.get("verification_goal_id")
        revision = accepted.get("diagnosis_revision")
        if (
            not isinstance(goal_id, str) or type(revision) is not int
            or accepted.get("scope_revision") != session.scope.revision
            or accepted.get("verification_goal") != turn.verification_goal.model_dump(mode="json")
            or accepted.get("action") != turn.action.model_dump(mode="json")
        ):
            raise ContractViolation("VERIFICATION_TURN_NOT_COMMITTED")
        related_reports = {
            event["payload"]["goal_id"]: event["payload"]
            for event in events if event["kind"] == "verification_report"
        }
        if goal_id in related_reports:
            pointer = related_reports[goal_id]
            if pointer.get("report_ref"):
                if session.store is None:
                    raise ContractViolation("VERIFICATION_REPORT_AUTHORITY_UNAVAILABLE")
                with session.store.transaction(write=False) as tx:
                    report = committed_report(tx, session.case.case_id, pointer)
            else:
                report = VerificationReport.model_validate(pointer)
            if not set(report.evidence_refs) <= session.active_evidence_ids():
                raise ContractViolation("VERIFICATION_REPORT_STALE")
            return report
        if any(
            event["kind"] == "verification_requested" and event["payload"].get("goal_id") == goal_id
            for event in events
        ):
            raise ContractViolation("VERIFICATION_ALREADY_DISPATCHED")
        if accepted.get("case_revision") != session.case.revision:
            raise ContractViolation("VERIFICATION_TURN_STALE")
        goal = turn.verification_goal.bind(
            goal_id=goal_id,
            case_id=session.case.case_id,
            diagnosis_revision=revision,
            requested_scope_ref=session.scope.scope_id,
        )
        session.trace.append("verification_requested", {
            "primitive": "REQUEST", "task_type": "VERIFY", "diagnosis_revision": revision,
            "goal_id": goal_id,
            "source_role": "diagnosis.general", "target_role": "diagnosis.verifier",
        })
        if not accepted.get("invocation") or not accepted.get("tool_call_id"):
            raise ContractViolation("VERIFICATION_REQUEST_REQUIRES_NATIVE_AUTHORITY")
        work = self.authorize(turn, goal, turn.verification_goal, CommunicationAction(
            invocation=accepted["invocation"], call_id=accepted["tool_call_id"],
        ))
        report = work if isinstance(work, VerificationReport) else await work.run()
        session.trace.append("verification_report_available", {
            "primitive": "REPORT" if report.agent_reported else "STATUS",
            "task_type": "VERIFY", "diagnosis_revision": revision,
            "requested_goal_id": goal_id,
            "goal_id": report.goal_id, "assignment_ref": report.assignment_ref,
            "status": report.conclusion,
            "report_ref": report.report_ref, "stop_reason": report.stop_reason,
        })
        return report


class _VerificationAssignmentSession:
    def __init__(
        self,
        runner: VerificationRunner,
        assembly: Assembly[VerificationHost],
        goal: VerificationGoal,
        context: ContextPack,
        focus: tuple[InvestigationTarget, ...] = (),
        *, request: RequestEnvelope | None = None,
    ) -> None:
        self.runner = runner
        self.assembly = assembly
        self.host = assembly.host
        self.assignment = assembly.assignment
        self.goal = goal
        self.context = context
        self.focus = focus
        self.request = request

    def create_work(self) -> VerificationWork:
        session = self.runner.session
        self.verifier_role = "diagnosis.verifier"
        self.verifier_actor = self.assignment.assignment_ref
        self.verifier_access = session.local_access(
            self.verifier_actor,
            self.verifier_seconds,
            raw_role="verifier",
            access_budget=self.host.access_budget(self.assignment, ACCESS_RESOURCES)
            if session.store
            else None,
            permits_observation=self.permits_observation,
            permits_raw=self.permits_raw,
            observation_is_fresh=self.observation_is_fresh,
            project_route_captures=True,
        )
        # The registry and immutable documents are shared. Delivery history and active
        # context belong to the current actor.
        platform_by_device = getattr(self.runner.probe_gw, "_device_platforms", {})
        self.verifier_skills = SkillSessionState(
            registry=session.skill_state.registry,
            platforms=frozenset(
                platform_by_device[device]
                for device in self.assignment.granted_scope.devices
                if device in platform_by_device
            ),
            protocol_domains=frozenset(session.scope.protocol_domains),
            capabilities=session.capabilities,
            allowed_operations=self.assignment.observation_operations,
        )
        self.verifier_skills.reuse_confirmed(session.skill_state)
        self.verifier_feedback: ReadFeedback | None = None
        self.refreshed_queries: set[tuple[str, str | None, str | None]] = set()
        self.attempted_queries: set[tuple[str, str | None, str | None]] = set()

        self.delivered_verifier_evidence: set[str] = set()
        self.delivered_cognition_versions: dict[str, set[int | str]] = {}
        self.request_cognition_versions: dict[str, set[int | str]] = {}
        self.report_claim_basis: dict[tuple[str, int], list[tuple[BoundRef, ...]]] = {}
        self.delivered_verification_reports: set[str] = set()
        self.cognition_hypothesis_versions = {
            target.hypothesis.ref: target.mechanism_version for target in self.goal.target_bindings
        }
        self.verifier_material_in_context: set[str] = set()
        self.consumed_material: set[str] = set()
        self.handoff_states: list[tuple] = []
        self.verifier_pool_feedback: dict[str, tuple] = {}
        self.delegation_disclosures: list[Callable] = []
        self.actual_source_proofs: list[CommunicationSourceProof] = []
        self.disclosure_gap = False
        self.history_archive_proofs: dict[tuple[str, str, str], tuple[int, ...]] = {}

        self.knowledge_deliveries: list[tuple[str, ...]] = []


        if self.verifier_access is not None:
            self.verifier_access.topology_devices = lambda: self.assignment.granted_scope.devices
            self.verifier_access.path_query = lambda goal: self.verifier_path(goal)
            self.verifier_access.replay_commands = lambda device: (
                self.runner.projector.exact_replay_commands(
                    device, lambda request: self.host.permits_observation(self.assignment, request),
                )
            )
            self.verifier_access.relations = self.verifier_relations
            self.verifier_access.topology_query_stamp = lambda: self.runner.projector.topology_query_stamp(
                self.verifier_access, lambda row: self.permits_observation(row) and self.observation_is_fresh(row),
            )
        planner = ModelVerificationPlanner(
            self.runner.model,
            self.assignment,
            self.context,
            capabilities=session.capabilities,
            record=session.trace.append,
            evidence_delivered=self.note_verifier_delivery,
            evidence_prepare=self.prepare_verifier_evidence if self.verifier_access else None,
            evidence_dispatch=self.dispatch_verifier_evidence,
            evidence_release=getattr(self.verifier_access, "release_projection", None),
            evidence_cleanup=self.clear_verifier_feedback,
            refresh_context=self.verifier_pack,
            investigation_focus=self.focus,
            preflight_reads=self.preflight_reads,
            prepare_closing_report=self.prepare_report,
            authorize_model_call=self.authorize_verifier_model_call,
            check_dispatch=self.check_verifier_dispatch,
            annotate_wire=self.verifier_access.annotate_wire if self.verifier_access else None,
            authorize_wire_material=self.authorize_verifier_material,
            before_model_call=self.charge_verifier_model_call,
            remaining_assignment_resources=self.remaining_assignment_resources,
            remaining_seconds=self.verifier_seconds,
            remaining_case_resources=self.remaining_case_resources,
            read_targets=self.executable_read_targets,
            reported_symptoms=self.context.diagnosis_goal.symptoms,
            discovery_available=(
                self.runner.scoping_runner is not None
                and bool(self.executable_read_targets() or self.verifier_relations().edges)
            ),
            evidence_available=self.verifier_access is not None,
            bind_history=self.bind_verifier_history,
            require_private_history=session.store is not None,
            detached_feedback=self.private_tool_feedback,
        )
        # Material identity is used for progress accounting only. Admission
        # and A.3 applicability continue to use their original authority IDs.
        self.material_keys: dict[tuple[str, str], str] = {}


        self.planner = planner
        worker = HypothesisVerificationAgent(
            planner=planner,
            host=self.host,
            ledger=session.ledger,
            max_rounds=self.runner.max_rounds,
            inspect_evidence=self.inspect_verifier if self.verifier_access else None,
            confirmed_material_deliveries=lambda: len(self.consumed_material),
            investigate=self.investigate,
            material_identity=self.material_identity,
            prepare_report=self.prepare_report,
            submit_claims=self.submit_claims,
            record_action=session.trace.append,
            check_action_context=self.check_verifier_context,
            close_evidence=self.clear_verifier_feedback,
            request_discovery=(
                self.discover_verifier_structure
            ) if self.runner.scoping_runner is not None else None,
            started=self.start_verification,
        )
        return VerificationWork(self.assignment, worker, self.commit)

    async def discover_verifier_structure(self, proposal):
        invocation, call_id = self.planner.last_invocation, self.planner.active_call_id
        if not invocation or not call_id:
            raise ContractViolation("DISCOVERY_PARENT_CALL_UNAVAILABLE")
        result = await self.runner.scoping_runner.discover_for_verification(
            proposal, self.assignment, self.host, permits_raw=self.permits_raw,
            permits_observation=self.permits_observation,
            parent_call=(invocation, call_id), disclosed=self.delegation_disclosures,
        )
        self.stage_verifier_handoff(result.observation_refs, result.span_refs)
        report = self.runner.scoping_runner.directed_report(
            result.communication_ref,
            AgentEndpoint(role="diagnosis.verifier", execution_ref=self.assignment.assignment_ref),
        )
        return result, (report.model_dump(mode="json", exclude_none=True) if report else None)

    def stage_verifier_handoff(
        self, references: Sequence[str], span_refs: Sequence[str] = (),
        *, projection_source: str = "HANDOFF",
    ) -> None:
        access = self.verifier_access
        if access is None:
            return
        locators = dict.fromkeys((observation_id, 0, None) for observation_id in references)
        for ref in span_refs:
            if (span := access.visible_span(ref)) is not None and span.stream == "stdout":
                locators[span.observation_id, span.start_byte, span.end_byte] = None
        for observation_id, start, end in locators:
            if access.archived_stdout_hint(observation_id, include_incomplete=True) is None:
                continue
            state = access.prepare_handoff(observation_id, end, start=start)
            if state is not None and state[0].get("windows"):
                self.handoff_states.append((
                    {**state[0], "_projection_source": projection_source}, *state[1:],
                ))

    def start_verification(self) -> None:
        session = self.runner.session
        session.trace.append("verification_started", {
            "case_id": self.goal.case_id, "assignment_ref": self.assignment.assignment_ref,
            "goal_id": self.goal.goal_id,
        })
        access = self.verifier_access
        if access is not None and access.raw_turn_capacity():
            self.stage_verifier_handoff(self.reference_cues())

    def reference_cues(self) -> tuple[str, ...]:
        access = self.verifier_access
        if access is None:
            return ()
        return tuple(
            ref for ref in self.goal.reference_cues
            if access.archived_stdout_hint(ref, include_incomplete=True) is not None
        )

    def clear_verifier_feedback(self) -> None:
        if self.verifier_access:
            self.verifier_access.discard_feedback()
        self.verifier_pool_feedback.clear()
        self.handoff_states.clear()

    def private_tool_feedback(self, call_id: str) -> dict | None:
        if (state := self.verifier_pool_feedback.get(call_id)) is None:
            return None
        feedback = state[0]
        return {
            **{key: value for key, value in feedback.items() if key != "windows"},
            "window_source_refs": [
                {key: value for key, value in window.items() if key != "text"}
                for window in feedback.get("windows", ())
            ],
        }

    def prepare_verifier_evidence(
        self, payload: dict, results: dict[str, dict], invocation: str,
        fits: Callable[[dict], bool],
    ) -> list[dict]:
        access = self.verifier_access
        assert access is not None
        present_topology_versions(
            payload.get("context", {}).get("topology", {}), self.verifier_relations().citation_basis(),
        )
        feedbacks = []
        if direct := access.take_feedback(consume=False):
            prepared = access.prepare_delivery(direct, invocation)
            if prepared.get("operation") == "query_topology":
                project_topology_material(prepared)
            payload["evidence_access_feedback"] = prepared
            feedbacks.append(prepared)
        for call_id, result in results.items():
            if (state := self.verifier_pool_feedback.get(call_id)) is None:
                continue
            feedback = access.revalidate_detached(state, f"{invocation}:{call_id}")[0]
            if feedback.get("operation") == "query_topology":
                project_topology_material(feedback)
            if feedback.get("windows"):
                feedback = {**feedback, "windows": [
                    {**window, "tool_call_id": call_id} for window in feedback["windows"]
                ]}
            result["evidence_access_feedback"] = feedback
            feedbacks.append(feedback)
        for index, state in enumerate(self.handoff_states):
            prepared = access.revalidate_detached(state, f"{invocation}:handoff:{index}")[0]
            feedbacks.append(prepared)

        def fits_windows(windows: list[dict]) -> bool:
            if windows:
                payload["evidence_working_set"] = windows
            else:
                payload.pop("evidence_working_set", None)
            return fits(payload)

        from anthill.case.evidence_access import projection_basis

        context = payload.get("context", {})
        decisions, associated = projection_basis(
            context,
            explicit=(*self.goal.evidence_refs, *self.goal.span_refs, *self.goal.reference_cues),
            confirmed_counter_reports=context.get("prior_verification_reports", ()),
        )
        windows = access.select_working_set(
            feedbacks, fits=fits_windows, terminal=payload.get("execution_phase") == "CLOSING",
            decision_refs=decisions, associated_refs=associated,
        )
        if windows:
            payload["evidence_working_set"] = windows
        else:
            payload.pop("evidence_working_set", None)
        remaining = access.remaining()
        assignment_budget = payload["progress"]["remaining_budget"]
        case_budget = payload.get("remaining_case_resources", {})
        for resource in (BudgetResource.MODEL_RAW_BYTES, BudgetResource.ARCHIVE_SCAN_BYTES):
            if resource in remaining:
                if resource in assignment_budget:
                    assignment_budget[resource] = remaining[resource]
                if resource in case_budget:
                    case_budget[resource] = self.remaining_case_resources().get(resource, 0)
        preview = access.preview_first_delivery_remaining(windows, feedbacks=feedbacks)
        for budget in (assignment_budget, case_budget):
            if BudgetResource.MODEL_RAW_BYTES.value in budget:
                budget[BudgetResource.MODEL_RAW_BYTES.value] = preview
        return windows

    def dispatch_verifier_evidence(
        self, payload: dict, results: tuple[dict, ...], invocation: str,
    ) -> None:
        if self.verifier_access is not None:
            self.verifier_access.dispatch_working_set(
                invocation, payload.get("evidence_working_set", []),
                feedbacks=[row["evidence_access_feedback"] for row in (payload, *results)
                           if isinstance(row.get("evidence_access_feedback"), dict)],
            )

    def verifier_seconds(self) -> float:
        session = self.runner.session
        return min(session.read_seconds(), self.host.remaining_seconds(self.assignment))

    def executable_read_targets(self) -> dict[str, list[dict]]:
        if self.host.remaining_budget(self.assignment).get("NETWORK_READ", 0) == 0:
            return {}
        gateway = self.runner.probe_gw
        return self.host.executable_read_targets(
            self.assignment, cli_candidates=gateway.cli_command_examples,
            admit_cli=gateway.admit_cli_request,
            require_network_view=self.runner.session.require_available_network_view,
        )

    def executable_path(self) -> bool:
        resources = self.host.remaining_budget(self.assignment)
        if resources.get("NETWORK_READ", 0) != 0 and self.executable_read_targets():
            return True
        records = self.visible_evidence()
        if any(row.fact.get("kind") not in {"raw_cli", *ROUTE_PROJECTION_KINDS} for row in records):
            return True
        if not self.verifier_access or resources.get("EVIDENCE_ACCESS", 0) == 0:
            return False
        if self.verifier_relations().edges:
            return True
        scan_budget = resources.get("ARCHIVE_SCAN_BYTES", 0)
        if resources.get("MODEL_RAW_BYTES", 0) == 0 or not scan_budget:
            return False
        projection_sources = {row.observation_id for row in records
                              if row.fact.get("kind") in ROUTE_PROJECTION_KINDS}
        sources = self.visible_rows()
        for row in sources:
            capture = self.verifier_access.route_projection_bytes(row.observation_id)
            scans = 1 if row.observation_id in projection_sources else 2
            if capture is not None and scans * capture <= scan_budget:
                return True
        return any(
            isinstance(size := hint.get("captured_bytes"), int) and 2 * size <= scan_budget
            for row in sources
            if (hint := self.verifier_access.archived_stdout_hint(
                row.observation_id, include_incomplete=True,
            )) is not None
        )

    def permits_observation(self, row: ObservationRecord) -> bool:
        request = row.request
        if request is None or not row.matches_request(request):
            return False
        if not self.host.permits_observation(self.assignment, request):
            return False
        if request.operation == READ_CLI:
            try:
                normalized, _ = self.runner.probe_gw.admit_cli_request(request)
            except (ContractViolation, PermissionDenied, UnsupportedCapability):
                return False
            return normalized.args == request.args
        return True

    def permits_raw(self, row: ObservationRecord, stream: OutputStream = "stdout") -> bool:
        session = self.runner.session
        return (
            row.case_id == session.case.case_id
            and row.status is ObservationStatus.SUCCEEDED
            and self.permits_observation(row)
            and self.observation_is_fresh(row)
            and all(
                expected is None or row.payload.get(name) == expected
                for name, expected in session.epochs.model_dump().items()
            )
            and (
                self.assignment.granted_scope.contains_exact_target(
                    InvestigationTarget(device=row.device)
                )
                or (stream == "stdout" and capture_is_exact(row))
            )
        )

    def observation_is_fresh(self, row: ObservationRecord, now: datetime | None = None) -> bool:
        now = self.host.now() if now is None else now
        return observation_fresh(row, now)

    def visible_rows(self) -> tuple[ObservationRecord, ...]:
        session = self.runner.session
        return tuple(row for row in session.committed_observations if self.permits_observation(row))

    def resolve_report_evidence(
        self, ref: str, field: str, *, delivered: bool = True,
    ) -> EvidenceRecord:
        session = self.runner.session
        session.refresh_projection_evidence()
        record = session.ledger.get(ref)
        source = next((row for row in session.committed_observations if record is not None
                       and row.observation_id == record.observation_id), None)
        return resolve_evidence(
            session.case.case_id, field, ref, record, source, epochs=session.epochs,
            active=(not session.ledger.invalidations(ref) and source is not None
                    and self.observation_is_fresh(source)
                    and (record is None or record.fact.get("kind") not in ROUTE_PROJECTION_KINDS
                         or self.verifier_access is not None
                         and self.verifier_access.projection_is_current(record))),
            permitted=self.permits_observation,
            delivered=not delivered or ref in self.delivered_verifier_evidence,
        )[0]

    def bind_cognition_version(self, ref: str, field: str, version: int | str, kind: str) -> str:
        return bind_delivered_version(
            ref, field, current=version, delivered=self.delivered_cognition_versions,
            request=self.request_cognition_versions, kind=kind,
        )

    def relevant_counter_reports(self) -> tuple[VerificationReport, ...]:
        # A premise or distinguishing Goal is the subject of its own REPORT,
        # but counterevidence to its bound mechanisms is still relevant.
        session = self.runner.session
        return tuple(
            report
            for target in self.goal.target_bindings
            for report in applicable_reports(
                session, target.hypothesis.ref, self.cognition_material, delivered=False,
            )
            if report.conclusion == "REFUTED"
            and report.target_version == target.mechanism_version
            and report.mechanism == target.mechanism
            and set(report.fault_targets) == set(target.fault_targets)
        )

    def project_foreign_receipts[T](self, value: T) -> T:
        """Project already authorized provenance without another actor's Receipt."""
        receipts = {
            f"receipt:{row['receipt_id']}": row
            for event in self.runner.session.trace.events
            if event["kind"] == "evidence_window_delivered"
            and (row := event["payload"]).get("actor") != self.verifier_actor
        }
        if not receipts:
            return value
        locate = self.verifier_access.topology_sources() if self.verifier_access else None

        def replace_receipt(match: Match[str]) -> str:
            ref = match.group()
            if (source := receipts.get(ref)) is None:
                return ref
            if locate is not None and (observation := locate(ref)) is not None:
                return source.get("evidence_ref") or observation
            return "source not available to this assignment"

        def project(item):
            if isinstance(item, str) and "receipt:" in item:
                return sub(r"\breceipt:[A-Za-z0-9_-]+", replace_receipt, item)
            if isinstance(item, dict):
                return {key: project(child) for key, child in item.items()}
            if isinstance(item, list):
                return [project(child) for child in item]
            return item

        return cast(T, project(value))

    def prepare_report(self, action: ReportVerification, rounds: int) -> VerificationReport:
        self.check_verifier_context()
        self.host.authorize_turn(self.assignment)
        if self.planner.last_invocation is None or self.planner.active_call_id is None:
            raise ContractViolation("VERIFICATION_NATIVE_REPORT_REQUIRED")
        session = self.runner.session
        goal = self.goal
        if len(set(action.basis_refs)) != len(action.basis_refs):
            raise ReferenceIssue(
                "REPORT", "DUPLICATE_BASIS", "basis_refs", "",
                guidance="Submit each supporting reference only once.",
            )
        claims: dict[str, BoundRef] = {}
        material: dict[str, BoundRef] = {}
        claim_sources: dict[str, dict[str, None]] = {}
        material_receipts: dict[str, tuple[str, ...]] = {}
        receipts = {
            f"receipt:{row['receipt_id']}": row
            for event in session.trace.events
            if event["kind"] == "evidence_window_delivered"
            and (row := event["payload"]).get("substantive")
        }
        own_receipts = {
            EvidenceAccess.window_key(row) + (row["slice_digest"],): ref
            for ref, row in receipts.items() if row["actor"] == self.assignment.assignment_ref
        }
        pending = [(ref, None, f"basis_refs[{index}]", None) for index, ref in enumerate(action.basis_refs)]
        while pending:
            ref, version, field, source_claim = pending.pop(0)
            if claim := session.epistemic.claims.get(canonical_ref(ref)):
                if version is None:
                    ref = self.bind_cognition_version(ref, field, claim.version, "CLAIM")
                elif version != claim.version or version not in self.delivered_cognition_versions.get(ref, ()):
                    raise ReferenceIssue("CLAIM", "NOT_DELIVERED", field, ref)
                if ref in claims:
                    continue
                subject = BoundRef(ref=ref, version=claim.version)
                claims[ref] = subject
                current_bases = {
                    row.basis for row in session.epistemic.claim_evaluations.values()
                    if row.subject == subject and row.status is not None
                }
                current_bases.update(
                    (row.source,) for row in session.epistemic.relations.values() if row.target == subject
                )
                stored_bases = tuple(current_bases)
                projected_bases = self.project_foreign_receipts([
                    [pin.model_dump(mode="json") for pin in basis] for basis in stored_bases
                ])
                for delivered_basis in self.report_claim_basis.get((ref, claim.version), ()):
                    for basis, wire in zip(stored_bases, projected_bases, strict=True):
                        # A stable exact-range span preserves the original source
                        # identity here. An Observation locator alone does not.
                        if all(
                            row["ref"] == pin.ref or row["ref"].startswith("span:")
                            for pin, row in zip(basis, wire, strict=True)
                        ) and delivered_basis == tuple(BoundRef.model_validate(row) for row in wire):
                            pending.extend((pin.ref, pin.version, field, subject.ref) for pin in basis)
                continue
            # A Claim may point to a window originally delivered to its producer.
            # The new verifier must have received the identical authorized bytes.
            if version is not None and ref == version and ref in receipts:
                original = receipts[ref]
                key = EvidenceAccess.window_key(original) + (original["slice_digest"],)
                if replacement := own_receipts.get(key):
                    ref = version = replacement
            current = self.cognition_material(ref, field, delivered=True)
            if version is not None and current != version:
                raise ReferenceIssue("EVIDENCE", "STALE", field, ref)
            canonical = canonical_ref(ref) if topology_ref(ref) else ref
            material[canonical] = BoundRef(ref=canonical, version=current)
            if self.verifier_access is not None and (ids := self.verifier_access.citation_receipts(ref, field)):
                material_receipts[canonical] = ids
            if source_claim is not None:
                claim_sources.setdefault(source_claim, {})[canonical] = None
        if action.status in {"SUPPORTED", "REFUTED", "PROVISIONAL"} and not any(
            not topology_ref(ref) for ref in material
        ):
            raise ReferenceIssue(
                "REPORT", "EVIDENCE_BASIS_REQUIRED", "basis_refs", "",
                guidance="Cite actual evidence delivered to this assignment for a directional assessment.",
            )
        refutations = {report.report_ref for report in self.relevant_counter_reports()}
        for index, ref in enumerate(action.reviewed_report_refs):
            if ref not in refutations or ref not in self.delivered_verification_reports:
                raise ReferenceIssue(
                    "REPORT", "NOT_DELIVERED", f"reviewed_report_refs[{index}]", ref,
                    guidance="Use a current, delivered counter-report or omit an unreviewed reference.",
                )
        observations = []
        for ref in material:
            if record := session.ledger.get(ref):
                observations.append(record.observation_id)
            elif row := receipts.get(ref):
                observations.append(row["observation_id"])
            elif self.verifier_access and ref.startswith("span:"):
                if span := self.verifier_access.visible_span(ref):
                    observations.append(span.observation_id)
        closing_reason = self.planner.closing_reason
        # A constrained exit without an assessment records unfinished work.
        incomplete = action.incomplete or (action.status is None and closing_reason is not None)
        return VerificationReport(
            report_ref=report_ref(self.assignment.assignment_ref),
            native_invocation=self.planner.last_invocation,
            native_call_id=self.planner.active_call_id,
            case_id=session.case.case_id,
            goal_id=goal.goal_id,
            assignment_ref=self.assignment.assignment_ref,
            coverage=goal.verification_scope,
            target_ref=goal.subject_ref,
            target_version=goal.mechanism_version,
            scope_revision=session.scope.revision,
            task_revision=session.case.task.revision,
            mechanism=goal.mechanism_statement,
            fault_targets=goal.mechanism_fault_targets,
            goal_question=goal.proposition,
            conclusion=action.status,
            rationale=action.rationale,
            basis_refs=action.basis_refs,
            material=tuple(material.values()),
            claims=tuple(claims.values()),
            claim_sources={claim: tuple(refs) for claim, refs in claim_sources.items()},
            material_receipts=material_receipts,
            evidence_refs=tuple(ref for ref in material if ref.startswith("ev:")),
            observation_refs=tuple(dict.fromkeys(observations)),
            span_refs=tuple(ref for ref in material if ref.startswith("span:")),
            reviewed_report_refs=action.reviewed_report_refs,
            unresolved_conditions=action.unresolved,
            limitations=action.limitations,
            answer=action.rationale,
            execution_outcome="PARTIAL" if incomplete else "COMPLETED",
            closing_reason=closing_reason,
            agent_reported=True,
            decision_impact=goal.expected_decision_impact,
            stop_reason="AGENT_STOPPED",
            rounds=rounds,
        )

    def cognition_material(self, ref: str, field: str, *, delivered: bool = False) -> str:
        if topology_ref(ref):
            basis = self.verifier_relations().citation_basis().get(canonical_ref(ref))
            if basis is None:
                raise ReferenceIssue("STRUCTURE", "NOT_CURRENT_OR_DELIVERED", field, ref)
            stamp = topology_version(basis)
            if delivered:
                self.bind_cognition_version(ref, field, stamp, "STRUCTURE")
            return stamp
        if ref.startswith("receipt:"):
            if self.verifier_access is None:
                raise ReferenceIssue("EVIDENCE_RECEIPT", "OUTSIDE_SCOPE", field, ref)
            if delivered and not self.verifier_access.confirmed_stdout_receipt(ref):
                raise ReferenceIssue("EVIDENCE_RECEIPT", "NOT_DELIVERED", field, ref)
            if self.verifier_access.topology_raw_observation(ref) is None:
                raise ReferenceIssue("EVIDENCE_RECEIPT", "STALE", field, ref)
            return ref
        if ref.startswith("span:"):
            if self.verifier_access is None:
                raise ReferenceIssue("EVIDENCE_SPAN", "OUTSIDE_SCOPE", field, ref)
            self.verifier_access.resolve_span(ref, field, delivered=delivered)
            return ref
        candidate = self.runner.session.ledger.get(ref)
        raw = candidate is not None and candidate.fact.get("kind") == "raw_cli"
        row = self.resolve_report_evidence(ref, field, delivered=delivered and not raw)
        if row.fact.get("kind") == "raw_cli":
            if self.verifier_access is not None:
                raise self.verifier_access.raw_cognition_issue(row.observation_id, field, ref, delivered=delivered)
            raise ReferenceIssue("EVIDENCE", "QUOTE_REQUIRED", field, ref)
        return evidence_pin(row)

    def submit_claims(self, action: SubmitClaims) -> tuple[bool, dict[str, str]]:
        session = self.runner.session
        invocation, call_id = self.planner.last_invocation, self.planner.active_call_id
        if invocation is None or call_id is None:
            raise ContractViolation("COGNITION_NATIVE_CALL_REQUIRED")
        self.check_verifier_context()

        def validate_transaction(tx: DomainTransaction) -> None:
            if tx.get(session.case.case_id) != session.case:
                raise ContractViolation("MODEL_CASE_CONTEXT_CHANGED")
            self.host.authorize_turn(self.assignment)

        try:
            return commit_cognition(
                session, action, producer=Producer(
                    role="diagnosis.verifier", assignment_ref=self.assignment.assignment_ref,
                ),
                tool_call=(invocation, call_id), revision=self.goal.diagnosis_revision,
                resolve_material=lambda ref, field: self.cognition_material(ref, field, delivered=True),
                current_material=self.cognition_material,
                bind_version=self.bind_cognition_version,
                assigned_hypotheses=self.cognition_hypothesis_versions,
                validate_transaction=validate_transaction, evidence_access=self.verifier_access,
            )
        except (OSError, SQLiteError) as exc:
            raise RuntimeError("VERIFICATION_PERSISTENCE_ERROR") from exc

    def bind_read_hypothesis_version(self, ref: str, field: str) -> str:
        identity = canonical_ref(ref)
        binding = next(
            (target for target in self.goal.target_bindings if target.hypothesis.ref == identity), None,
        )
        row = self.runner.session.epistemic.hypothesis(identity)
        guidance = (
            "Use the exact version_ref delivered to this assignment, or omit the association."
        )
        if binding is None or ref != f"{identity}@{binding.hypothesis.version}":
            raise ReferenceIssue("HYPOTHESIS", "OUTSIDE_SCOPE", field, "", guidance=guidance)
        if row is None or (
            row.mechanism_version != binding.mechanism_version
            or row.mechanism != binding.mechanism
            or set(row.fault_targets) != set(binding.fault_targets)
        ):
            raise ReferenceIssue(
                "HYPOTHESIS", "STALE", field, "",
                guidance="This assignment's bound mechanism is no longer applicable.",
            )
        return self.bind_cognition_version(ref, field, binding.hypothesis.version, "HYPOTHESIS")

    def preflight_reads(self, action, observes: bool) -> None:
        """Prevent same-response dependencies before any verifier action is executed."""
        session = self.runner.session
        if isinstance(action, InspectEvidenceAction):
            query = action.request.root
            if getattr(query, "ref", "").startswith("local:") or (
                self.verifier_access is not None and not self.verifier_access.knows_cursor(action.request)
            ):
                raise ContractViolation("VERIFICATION_BATCH_REQUIRES_INDEPENDENT_ARCHIVE_QUERIES")
            if not observes:
                return
            observations = {row.observation_id for row in self.visible_rows()}
            if isinstance(query, (ReadEvidenceAction, SearchEvidenceAction)):
                if not set(query.observation_ids) <= observations:
                    raise PermissionDenied("VERIFICATION_BATCH_OBSERVATION_NOT_VISIBLE")
            return
        if isinstance(action, (ReadCliAction, ReadNetworkAction)):
            bind_read_hypotheses(
                action.request.hypothesis_refs,
                self.goal.hypothesis_refs,
                self.bind_read_hypothesis_version,
            )
        if isinstance(action, ReadCliAction):
            proposal = action.request
            request, _ = self.runner.probe_gw.admit_cli_request(ReadRequest(
                case_id=session.case.case_id, request_id="verification-batch-preflight",
                device=proposal.device, operation=READ_CLI, args={"command": proposal.command},
            ))
        elif isinstance(action, ReadNetworkAction):
            request = diagnosis_read_request(
                session.case.case_id, "verification-batch-preflight", action.request,
            )
            session.require_available_network_view(request)
        else:
            return
        if not self.host.permits_observation(self.assignment, request):
            raise PermissionDenied("OBSERVATION_OUTSIDE_ASSIGNMENT")

    def visible_evidence(self) -> tuple[EvidenceRecord, ...]:
        session = self.runner.session
        observations = {
            row.observation_id
            for row in self.visible_rows()
            if row.status is ObservationStatus.SUCCEEDED and self.observation_is_fresh(row)
        }
        return tuple(
            row
            for row in session.ledger.active_for_case(session.case.case_id)
            if row.observation_id in observations
            and (
                row.version.config_epoch is None
                or session.epochs.config_epoch is None
                or row.version.config_epoch == session.epochs.config_epoch
            )
            and (
                row.version.state_epoch is None
                or session.epochs.state_epoch is None
                or row.version.state_epoch == session.epochs.state_epoch
            )
            and (row.fact.get("kind") not in ROUTE_PROJECTION_KINDS
                 or self.verifier_access is not None and self.verifier_access.projection_is_current(row))
        )


    def note_graph_delivery(self, graph: dict) -> None:
        note_cognition_delivery(self.request_cognition_versions, graph)
        for node in graph.get("nodes", ()):
            if node.get("kind") != "claim":
                continue
            basis = self.report_claim_basis.setdefault((node["ref"], node["version"]), [])
            for row in node.get("evaluations", ()):
                evidence = ClaimEvaluation.model_validate(row).basis
                if evidence not in basis:
                    basis.append(evidence)
        for row in graph.get("relations", ()):
            relation = Relation.model_validate(row)
            key = (relation.target.ref, relation.target.version)
            if relation.target.version in self.request_cognition_versions.get(relation.target.ref, ()):
                basis = self.report_claim_basis.setdefault(key, [])
                if (relation.source,) not in basis:
                    basis.append((relation.source,))

    def note_verifier_delivery(self, payload: dict, results: tuple[dict, ...], invocation: str) -> None:
        context = payload.get("context", {})
        self.request_cognition_versions.clear()
        self.note_graph_delivery(context.get("cognition_graph") or {})
        for result in (payload, *results):
            if isinstance(feedback := result.get("evidence_access_feedback"), dict):
                self.note_graph_delivery(feedback.get("cognition_graph") or {})
        if prior := context.get("prior_verification_reports"):
            saved = self.project_foreign_receipts({
                report.report_ref: report_wire(report)
                for report in self.runner.session.completed_reports.values() if report.report_ref
            })
            self.delivered_verification_reports.update(
                row["report_ref"] for row in prior if row == saved.get(row.get("report_ref"))
            )
        topology = context.get("topology") or {}
        projections = [topology, *(
            feedback for result in (payload, context, *results)
            if isinstance(feedback := result.get("evidence_access_feedback"), dict)
            and feedback.get("operation") == "query_topology"
        )]
        for projection in projections:
            note_topology_delivery(self.request_cognition_versions, projection)
        for ref, versions in self.request_cognition_versions.items():
            self.delivered_cognition_versions.setdefault(ref, set()).update(versions)
        if self.verifier_access is not None:
            self.verifier_access.confirm_topology_versions(topology)
            windows = payload.get("evidence_working_set", [])
            new_refs = list(self.verifier_access.confirm_working_set(
                invocation, windows,
            ))
            for result in (payload, *results):
                feedback = result.get("evidence_access_feedback")
                new_refs.extend(self.verifier_access.delivered(feedback, invocation))
                if ref := self.verifier_access.delivered_inspected_evidence(feedback):
                    self.delivered_verifier_evidence.add(ref)
            self.verifier_material_in_context.update(
                window["receipt_id"] for window in windows
                if window.get("text") and window.get("receipt_id") in self.verifier_access.receipts
            )
            self.note_new_material(tuple(new_refs), invocation)
        self.delivered_verifier_evidence.update(
            row["evidence_id"] for row in context.get("evidence_summary", [])
            if row.get("active", True) and row.get("epoch_match") != "MISMATCH"
            and row.get("fact")
        )
        if self.verifier_access is not None:
            raw_refs = {
                row["evidence_id"] for row in context.get("observation_summary", ())
                if row.get("evidence_id") and row["active"]
                and row["epoch_match"] != "MISMATCH"
                and self.verifier_access.delivered_answer_receipts(row["observation_id"])
            }
            self.delivered_verifier_evidence.update(raw_refs)
            self.verifier_material_in_context.update(raw_refs)
        for result in (payload, *results):
            feedback = result.get("evidence_access_feedback")
            if isinstance(feedback, dict) and feedback.get("active") is True:
                normalized = feedback.get("normalized_evidence")
                if (isinstance(normalized, dict) and normalized.get("fact")
                        and feedback.get("epoch_match") != "HISTORICAL"):
                    self.delivered_verifier_evidence.add(normalized["evidence_id"])
                    self.verifier_material_in_context.add(normalized["evidence_id"])
        delivered_knowledge = tuple(
            self.verifier_skills.canonical_ref(KnowledgeSlice.model_validate(row))
            for row in context.get("knowledge_slices", ()) if row.get("content")
        )
        if delivered_knowledge and (
            not self.knowledge_deliveries or delivered_knowledge != self.knowledge_deliveries[-1]
        ):
            self.knowledge_deliveries.append(delivered_knowledge)
            self.verifier_skills.confirm_delivery(delivered_knowledge)

        # Record exactly the trusted, acknowledged SDK input. Do not derive
        # the source envelope from the report's basis or final working set.
        try:
            if not self.delegation_disclosures:
                raise PermissionDenied("COMMUNICATION_SOURCE_PROOF_UNAVAILABLE")
            self.actual_source_proofs.append(self.delegation_disclosures[-1].freeze())
        except (DomainError, KeyError, ValueError, AttributeError) as exc:
            self.disclosure_gap = True
            self.runner.session.trace.append("verification_disclosure_unresolved", {
                "assignment_ref": self.assignment.assignment_ref,
                "invocation": invocation, "failure_type": type(exc).__name__,
                "reason": str(exc).partition(":")[0] if isinstance(exc, DomainError) else "UNPROVEN",
            })

    def require_discovery_reports(self, results: tuple[dict, ...], recipient=None) -> None:
        for result in results:
            report = result.get("discovery_report")
            if report is None:
                continue
            runner = self.runner.scoping_runner
            current = runner.directed_report(
                report.get("message_id"),
                AgentEndpoint(role="diagnosis.verifier", execution_ref=self.assignment.assignment_ref), recipient,
            ) if runner is not None else None
            if current is None or current.model_dump(mode="json", exclude_none=True) != report:
                raise PermissionDenied("SCOPING_REPORT_DISCLOSURE_CHANGED")

    def authorize_verifier_material(self, payload: dict, results: tuple[dict, ...]) -> None:
        session = self.runner.session
        if self.request is not None:
            if session.store is None:
                raise PermissionDenied("VERIFICATION_REQUEST_DISCLOSURE_UNPROVEN")
            with session.store.transaction(write=False) as tx:
                if tx.communication(self.goal.case_id, self.request.message_id,
                                    receiver=self.request.receiver) != self.request:
                    raise PermissionDenied("VERIFICATION_REQUEST_AUTHORITY_CHANGED")
                require_report_disclosure_sources(session, tx, tx.diagnosis_events(self.goal.case_id),
                                                  self.request.message_id, self.cognition_material)
        self.require_discovery_reports(results)
        require_shareable_report_wire(
            self.runner.session, self.cognition_material, payload, results,
        )
        if prior := payload.get("context", {}).get("prior_verification_reports"):
            applicable = self.project_foreign_receipts({
                row.report_ref: report_wire(row) for row in self.relevant_counter_reports()
            })
            if any(row != applicable.get(row.get("report_ref")) for row in prior):
                raise PermissionDenied("MODEL_WIRE_REPORT_UNAUTHORIZED")
        if self.verifier_access is not None:
            self.verifier_access.authorize_wire(payload, results)

    def bind_verifier_history(self, payload: dict, results: tuple[dict, ...]) -> Callable[[], None]:
        proof = bind_disclosed_sources(
            self.runner.session, payload, results,
            permitted=lambda row: self.permits_observation(row) and self.observation_is_fresh(row),
            relations=self.verifier_relations, access=self.verifier_access, skills=self.verifier_skills,
            report_material=self.cognition_material, archive_proofs=self.history_archive_proofs,
        )

        def validate(recipient=None):
            proof(recipient)
            self.require_discovery_reports(results, recipient)

        def freeze() -> CommunicationSourceProof:
            sources = proof.freeze()
            if self.request is None:
                return sources
            return sources.model_copy(update={
                "communications": tuple(sorted(set(sources.communications) | {self.request.message_id})),
            })

        validate.freeze = freeze
        if "context" in payload:
            self.delegation_disclosures.append(validate)
        return validate

    def note_new_material(self, refs: tuple[str, ...], invocation: str) -> None:
        if not refs:
            return
        assert self.verifier_access is not None
        session = self.runner.session
        observations = {row.observation_id: row for row in session.committed_observations}
        new = []
        for ref in refs:
            if ref.startswith("receipt:"):
                receipt = self.verifier_access.receipts[ref.removeprefix("receipt:")]
                source = observations.get(receipt.observation_id)
                if source is None or source.request is None:
                    continue
                query = diagnosis_read_key(source.request, session.epochs)
                identity = repr((query, receipt.stream, receipt.blob_digest, receipt.start, receipt.end))
            else:
                record = session.ledger.get(ref)
                if record is None:
                    continue
                identity = self.material_identity(ref, record.observation_id)
            if identity not in self.consumed_material:
                self.consumed_material.add(identity)
                new.append(ref)
        session.trace.append("verification_material_delivery", {
            "assignment_ref": self.assignment.assignment_ref, "invocation": invocation,
            "confirmed_new_coverage_refs": list(refs), "novel_material_refs": new,
        })

    def verifier_path(self, goal: PathQuery) -> PathResult:
        return reconstruct_path(
            goal, self.verifier_relations(),
            self.runner.projector.current_path_evidence,
            deadline=monotonic() + max(0, self.verifier_seconds()),
        ).model_copy(update={"case_revision": self.runner.session.case.revision})

    def verifier_relations(
        self, *, raw_material: Callable[[str], str | None] | None = None,
    ) -> TopologySelection:
        return self.runner.projector.structural_projection(
            permitted=lambda row: self.permits_observation(row) and self.observation_is_fresh(row),
            role_access=self.verifier_access,
            devices=self.assignment.granted_scope.devices,
            raw_material=raw_material,
        )

    def unavailable_goal_material(self, ref: str) -> str:
        session = self.runner.session
        evidence = session.ledger.get(ref)
        if evidence is None:
            return "EVIDENCE_NOT_CURRENT"
        origin = next(
            (row for row in session.committed_observations
             if row.observation_id == evidence.observation_id),
            None,
        )
        if origin is None:
            return "EVIDENCE_SOURCE_UNAVAILABLE"
        if not self.permits_observation(origin):
            return "EVIDENCE_OUTSIDE_ASSIGNMENT"
        if (
            session.ledger.invalidations(ref) or not self.observation_is_fresh(origin)
            or any(expected and origin.payload.get(name) != expected
                   for name, expected in session.epochs.model_dump().items())
        ):
            return "EVIDENCE_STALE"
        return "EVIDENCE_PROJECTION_UNAVAILABLE"

    def verifier_pack(self) -> ContextPack:
        session = self.runner.session
        material = InMemoryEvidenceLedger()
        # Filter only the ambient view. Search, read and citation checks still
        # operate on the entire granted scope and the actor's actual deliveries.
        records = self.visible_evidence()
        focus = {item.device for item in self.focus}
        focus.update(device for target in self.goal.target_bindings for device in target.fault_targets)
        cues = set(self.reference_cues())
        cues.update(row.observation_id for row in records if row.evidence_id in
                    (*self.goal.evidence_refs, *self.delivered_verifier_evidence))
        if self.verifier_feedback:
            cues.add(self.verifier_feedback.observation_id)
        if self.verifier_access:
            cues.update(row.observation_id for row in self.verifier_access.receipts.values())
            cues.update(span.observation_id for ref in self.goal.span_refs
                        if (span := self.verifier_access.visible_span(ref)) is not None)
        visible = self.visible_rows()
        focus.update(row.device for row in visible if row.observation_id in cues)
        observations = tuple(row for row in visible if row.device in focus)
        scoped_observations = {row.observation_id for row in observations}
        records = tuple(row for row in records if row.observation_id in scoped_observations)
        for row in records:
            # Archive-backed projections are delivered by EvidenceAccess with
            # an actor-specific acknowledgement and byte budget.
            if row.fact.get("kind") not in ROUTE_PROJECTION_KINDS:
                material.append_once(row)
        catalog, omitted_catalog = self.verifier_skills.catalog()
        slices, omitted_slices = self.verifier_skills.slices(for_model=True)
        feedback = self.verifier_feedback
        if feedback is not None and self.verifier_access is not None:
            feedback = feedback.model_copy(
                update={
                    "archived_stdout": self.verifier_access.archived_stdout_hint(
                        feedback.observation_id
                    ),
                }
            )
        reference_cues = self.reference_cues()
        topology_sources = self.verifier_access.topology_sources() if self.verifier_access is not None else None

        def permitted_context_material(ref: str) -> bool:
            if ref.startswith(("span:", "receipt:")):
                return topology_sources is not None and topology_sources(ref) in scoped_observations
            if ref.startswith(("obs:", "observation:")):
                return ref.removeprefix("observation:") in scoped_observations
            return material.get(ref) is not None

        result = build_context_pack(
            case=session.case,
            scope=self.assignment.granted_scope,
            network_view=session.network_context,
            ledger=material,
            capabilities=session.capabilities,
            budget=session.budget,
            budget_stage="VERIFICATION",
            epochs=session.epochs,
            observations=observations,
            relation_projection=self.runner.projector.structural_projection(
                permitted=lambda row: row.observation_id in scoped_observations and self.observation_is_fresh(row),
                role_access=self.verifier_access,
                devices=frozenset(focus) & self.assignment.granted_scope.devices,
                raw_material=topology_sources,
            ),
            permitted_context_material=permitted_context_material,
            read_feedback=feedback,
            skill_catalog=catalog,
            omitted_skills=omitted_catalog,
            knowledge_slices=slices,
            omitted_knowledge_slices=omitted_slices,
            skill_feedback=self.verifier_skills.take_feedback(),
            retained_spans=self.verifier_access.spans(limit=None) if self.verifier_access else (),
            focus=ContextPackFocus(
                object_hints=tuple(sorted(focus)),
                observation_refs=reference_cues,
                evidence_max_items=24,
                evidence_detail_ids=tuple(
                    ref
                    for ref in (
                        *self.goal.evidence_refs,
                        *(self.verifier_feedback.evidence_refs if self.verifier_feedback else ()),
                    )
                    if ref and material.get(ref) is not None
                ),
            ),
        )
        raw_sources = {
            row.observation_id for row in observations
            if self.verifier_access and self.verifier_access.archived_stdout_hint(
                row.observation_id, include_incomplete=True,
            ) is not None
        }
        raw_text_devices = sorted({
            row.device for row in observations if row.observation_id in raw_sources
        })
        goal_material = {
            row.evidence_id: (
                "STRUCTURED" if row.fact.get("kind") != "raw_cli"
                else "ARCHIVE_INSPECTABLE" if row.observation_id in raw_sources
                else "RAW_CAPTURE_OUTSIDE_ASSIGNMENT" if any(
                    origin.observation_id == row.observation_id and not self.permits_raw(origin)
                    for origin in observations
                )
                else "RAW_ARCHIVE_UNAVAILABLE"
            )
            for row in records if row.evidence_id in self.goal.evidence_refs or (
                self.verifier_feedback and row.evidence_id in self.verifier_feedback.evidence_refs
            )
        }
        omitted_goal_material: dict[str, int] = {}
        for ref in self.goal.evidence_refs:
            if ref not in goal_material:
                reason = self.unavailable_goal_material(ref)
                if reason in {"EVIDENCE_STALE", "EVIDENCE_PROJECTION_UNAVAILABLE"}:
                    goal_material[ref] = reason
                else:
                    omitted_goal_material[reason] = omitted_goal_material.get(reason, 0) + 1
        return result.model_copy(
            update={
                "authorized_investigation": {
                    "network_view_capabilities": session.network_view_capabilities(
                        lambda row: self.permits_observation(row) and self.observation_is_fresh(row),
                    ),
                },
                "prior_verification_reports": self.project_foreign_receipts([
                    report_wire(report) for report in self.relevant_counter_reports()
                ]),
                "cognition_graph": self.project_foreign_receipts(cognition_view(
                    session.epistemic, self.cognition_material,
                    hypothesis_refs=self.goal.hypothesis_refs,
                    assignment_ref=self.assignment.assignment_ref,
                )) if session.epistemic.has_cognition else None,
                "evidence_access_options": (
                    {
                        "available": True,
                        "raw_text_authorized": bool(raw_text_devices),
                        "raw_text_devices": raw_text_devices,
                        "reference_cues": list(reference_cues),
                        "goal_material_access": goal_material,
                        "omitted_goal_material": omitted_goal_material,
                        "delivered_evidence_refs": sorted(
                            row.evidence_id for row in records
                            if row.fact.get("kind") != "raw_cli"
                            and row.evidence_id in self.delivered_verifier_evidence
                        ),
                        "normalized_config_devices": sorted(
                            self.assignment.normalized_config_devices
                        ),
                        "delivered_windows": self.verifier_access.delivered_windows(),
                        "delivered_projections": [
                            {"evidence_id": row.evidence_id, "observation_id": row.observation_id,
                             "coverage": row.coverage.model_dump(mode="json"),
                             "version": row.version.model_dump(mode="json")}
                            for row in records if row.evidence_id in self.delivered_verifier_evidence
                            and row.fact.get("kind") in ROUTE_PROJECTION_KINDS
                        ][-12:],
                        "remaining": self.verifier_access.remaining(),
                        "query_topology": True,
                    }
                    if self.verifier_access
                    else {}
                ),
                "available_capabilities": tuple(
                    item
                    for item in result.available_capabilities
                    if item.operation in self.assignment.observation_operations
                ),
                "remaining_budget": {
                    BudgetResource(resource): amount
                    for resource, amount in self.host.remaining_budget(self.assignment).items()
                },
            }
        )

    def check_verifier_context(self) -> None:
        session = self.runner.session
        if self.verifier_access is not None and self.verifier_access.allow_text != session.allow_model_raw_output:
            raise PermissionDenied("MODEL_WIRE_RAW_POLICY_CHANGED")
        if self.assignment.granted_scope.task_contract_revision != session.case.task.revision:
            raise PermissionDenied("STALE_TASK_CONTRACT")
        if self.assignment.granted_scope.revision != session.scope.revision:
            raise PermissionDenied("DIAGNOSIS_READ_SCOPE_CHANGED")
        if session.store is not None:
            with session.store.transaction(write=False) as tx:
                stored = tx.get(session.case.case_id)
                if stored.task != session.case.task:
                    raise PermissionDenied("STALE_TASK_CONTRACT")
                if stored.status is not CaseStatus.RUNNING:
                    raise PermissionDenied("CASE_INACTIVE")
                session.require_current_read_context(tx, ())

    async def investigate(
        self,
        action: ReadNetworkAction | ReadCliAction | LoadSkillAction,
    ) -> ReadFeedback | str:
        session = self.runner.session
        if self.verifier_seconds() <= 0:
            raise ContractViolation("VERIFICATION_INVESTIGATION_DEADLINE")
        if isinstance(action, LoadSkillAction):
            return session.load_skill(
                action.request,
                self.verifier_skills,
                self.goal.hypothesis_refs,
                self.verifier_actor,
            )
        read = action.request
        op = action.request.operation if isinstance(action, ReadNetworkAction) else READ_CLI
        try:
            if op not in self.assignment.observation_operations:
                raise PermissionDenied("OBSERVATION_OPERATION_NOT_AUTHORIZED")
            if isinstance(action, ReadNetworkAction) and op == READ_CLI:
                raise ContractViolation("USE_READ_CLI_FOR_COMMAND")
            observations = InMemoryObservationStore()
            gateway = self.runner.read_coordinator.read_gateway(
                session.case, observations, self.verifier_role
            )
            session.refresh_projection_evidence()
            seconds = self.verifier_seconds()
            if isinstance(action, ReadCliAction):
                admitted = admit_cli_read(
                    case=session.case,
                    proposal=action.request,
                    hypothesis_refs=self.goal.hypothesis_refs,
                    bind_hypothesis_version=self.bind_read_hypothesis_version,
                    budget=None,
                    gateway=gateway,
                    observations=observations,
                    remaining_seconds=seconds,
                    task_ref=self.assignment.assignment_ref,
                )
            else:
                admitted = admit_diagnosis_read(
                    case=session.case,
                    proposal=action.request,
                    visible_evidence_ids={row.evidence_id for row in self.visible_evidence()},
                    hypothesis_refs=self.goal.hypothesis_refs,
                    bind_hypothesis_version=self.bind_read_hypothesis_version,
                    budget=None,
                    gateway=gateway,
                    observations=observations,
                    remaining_seconds=seconds,
                    task_ref=self.assignment.assignment_ref,
                )
            if not self.host.permits_observation(self.assignment, admitted.request):
                raise PermissionDenied("OBSERVATION_OUTSIDE_ASSIGNMENT")
            session.require_available_network_view(admitted.request)
            key = diagnosis_read_key(admitted.request, session.epochs)
            if session.store is not None:
                with session.store.transaction(write=False) as tx:
                    session.require_current_read_context(tx, ())
            previous = self.runner.read_coordinator.read_results.get(key)
            cached = self.runner.read_coordinator.committed_read_feedback(admitted.request)
            source = next(
                (
                    row
                    for row in reversed(session.committed_observations)
                    if (latest := cached or previous) and row.observation_id == latest.observation_id
                ),
                None,
            )
            now = self.host.now()
            fresh = (
                source is not None
                and self.permits_observation(source)
                and self.observation_is_fresh(source, now)
                and all(
                    expected is None or source.payload.get(name) == expected
                    for name, expected in session.epochs.model_dump().items()
                )
            )
            complete = (
                cached is not None
                and source is not None
                and fresh
                and cached.status.value == "SUCCEEDED"
                and not cached.truncated
                and (
                    self.verifier_access is not None
                    and self.verifier_access.archived_stdout_hint(source.observation_id) is not None
                    or any(
                        (record := session.ledger.get(ref)) is not None
                        and record.fact.get("kind") != "raw_cli"
                        for ref in cached.evidence_refs
                    )
                )
                and set(cached.evidence_refs) <= session.active_evidence_ids()
            )
            if complete and cached is not None:
                if not read.refresh_reason:
                    session.trace.append(
                        "verification_observation_reused",
                        {
                            "assignment_ref": self.assignment.assignment_ref,
                            "goal_id": self.goal.goal_id,
                            "observation_id": cached.observation_id,
                            "purpose": read.purpose,
                        },
                    )
                    self.verifier_feedback = cached.model_copy(
                        update={
                            "adapter_calls": 0,
                            "physical_reads": 0,
                            "reused": True,
                        }
                    )
                    self.stage_loc_rib_projection(self.verifier_feedback)
                    if op == READ_CLI:
                        self.stage_verifier_handoff(
                            (self.verifier_feedback.observation_id,), projection_source="TOOL_RESULT",
                        )
                    return self.verifier_feedback
                if key in self.refreshed_queries:
                    raise ContractViolation("INVESTIGATION_REFRESH_ALREADY_ATTEMPTED")
            elif key in self.attempted_queries and (source is None or fresh):
                retry_failed_read = (
                    source is not None and source.status is not ObservationStatus.SUCCEEDED
                    and bool(read.refresh_reason) and key not in self.refreshed_queries
                )
                if not retry_failed_read:
                    raise ContractViolation("INVESTIGATION_READ_ALREADY_ATTEMPTED")
                self.refreshed_queries.add(key)
            self.host.charge_read(self.assignment, admitted.request)
            self.attempted_queries.add(key)
            if complete and read.refresh_reason:
                self.refreshed_queries.add(key)
        except (
            BudgetExceeded,
            ContractViolation,
            PermissionDenied,
            UnsupportedCapability,
        ) as exc:
            session.trace.append(
                "verification_read_rejected",
                {
                    "assignment_ref": self.assignment.assignment_ref,
                    "operation": op,
                    "device": read.device,
                    "reason": str(exc),
                },
            )
            raise

        session.trace.append(
            "verification_read_admitted",
            {
                "assignment_ref": self.assignment.assignment_ref,
                "goal_id": self.goal.goal_id,
                "request": admitted.request.model_dump(mode="json"),
                "hypothesis_refs": list(admitted.hypothesis_refs),
                "purpose": read.purpose,
                "refresh_reason": read.refresh_reason,
            },
        )
        await self.runner.read_coordinator.commit_read(
            admitted,
            self.verifier_role,
            self.verifier_seconds(),
            assignment=self.assignment,
            host=self.host,
        )
        assert session.read_feedback is not None
        self.verifier_feedback = session.read_feedback
        self.stage_loc_rib_projection(self.verifier_feedback)
        if op == READ_CLI and self.verifier_feedback.status is ObservationStatus.SUCCEEDED:
            self.stage_verifier_handoff(
                (self.verifier_feedback.observation_id,), projection_source="TOOL_RESULT",
            )
        return self.verifier_feedback

    def stage_loc_rib_projection(self, feedback: ReadFeedback) -> None:
        if (
            self.verifier_access is not None and feedback.request.operation == READ_BGP_ROUTE
            and feedback.status is ObservationStatus.SUCCEEDED
            and (capture := feedback.capture_scope) is not None
            and capture.get("capture") == "PREFIX_AND_MORE_SPECIFICS"
            and capture.get("requested_semantics") == "exact_prefix"
        ):
            self.verifier_access.publish_route_projection(feedback.observation_id)

    def inspect_verifier(self, action: EvidenceAction) -> bool | str:
        assert self.verifier_access is not None
        prior_spans = self.verifier_access.used_spans.copy()
        call_id = self.planner.active_call_id
        invocation = self.planner.last_invocation
        progress = self.verifier_access.execute(
            action, in_context=self.verifier_material_in_context,
            tool_call=(invocation, call_id) if invocation and call_id else None,
        )
        self.host.note_spans(self.assignment, self.verifier_access.used_spans)
        feedback = self.verifier_access.take_feedback(consume=False) or {}
        rejection = self.verifier_access.rejection_code
        if call_id and (state := self.verifier_access.detach_feedback()) is not None:
            self.verifier_pool_feedback[call_id] = state
        if feedback.get("status") in {"REUSED", "ALREADY_IN_CONTEXT", "REUSED_QUERY"}:
            return "REUSED"
        changed = progress or self.verifier_access.used_spans != prior_spans
        if feedback.get("status") in {"OK", "PARTIAL"} and feedback.get("windows"):
            if not changed and action.root.operation == "restore":
                return "RESTORED_FOLDED"
            return changed or "REUSED"
        return rejection or changed


    def remaining_case_resources(self) -> dict[str, int | None]:
        session = self.runner.session
        local = self.host.remaining_budget(self.assignment)
        return {
            resource.value: None if case_left is None or child_left is None else case_left + child_left
            for resource in session.budget.limits
            for case_left, child_left in [(session.budget.remaining(resource), local.get(resource.value, 0))]
        }

    def remaining_assignment_resources(self) -> dict[str, int | None]:
        remaining = self.host.remaining_budget(self.assignment)
        limit = getattr(self.runner.model, "role_call_limit", lambda _: None)("diagnosis.verifier")
        if limit is not None:
            calls = BudgetResource.LLM_CALL.value
            local = remaining.get(calls, 0)
            remaining[calls] = limit if local is None else min(local, limit)
        return remaining

    def check_verifier_dispatch(self) -> None:
        self.host.authorize_turn(self.assignment)
        self.check_verifier_context()
        if self.verifier_seconds() <= 0:
            raise TimeoutError

    def authorize_verifier_model_call(self) -> None:
        self.check_verifier_dispatch()
        self.runner.session.refresh_projection_evidence()
        if self.remaining_assignment_resources().get(BudgetResource.LLM_CALL.value, 0) == 0:
            raise BudgetExceeded(BudgetResource.LLM_CALL.value)

    def charge_verifier_model_call(self) -> None:
        self.authorize_verifier_model_call()
        self.host.charge_model_call(self.assignment)

    def material_identity(self, ref: str, origin: str) -> str:
        key = (ref, origin)
        if key not in self.material_keys:
            self.material_keys[key] = self.progress_material_key(ref, origin)
        return self.material_keys[key]

    def progress_material_key(self, ref: str, origin: str) -> str:
        session = self.runner.session
        if evidence := session.ledger.get(ref):
            fact = evidence.fact
            if fact.get("kind") in ROUTE_PROJECTION_KINDS:
                fact = {key: value for key, value in fact.items() if key != "archive_digest"}
            if fact.get("kind") == "raw_cli":
                source = next((row for row in session.committed_observations
                               if row.observation_id == evidence.observation_id), None)
                if source is not None and source.request is not None:
                    return repr((
                        diagnosis_read_key(source.request, session.epochs),
                        tuple((item.stream, item.digest, item.capture_complete)
                              for item in source.raw_output_refs if item.stream == "stdout"),
                    ))
            return dumps(
                (
                    evidence.subject_key,
                    fact,
                    evidence.coverage.model_dump(mode="json"),
                    evidence.capability,
                    evidence.parser_version,
                    evidence.semantic_model_version,
                    evidence.source_config_digest,
                    evidence.version.config_epoch,
                    evidence.version.state_epoch,
                    evidence.version.version_scope,
                ),
                sort_keys=True,
            )
        span = (
            self.verifier_access.visible_span(ref)
            if self.verifier_access and ref != origin
            else None
        )
        source = next(
            (
                row
                for row in reversed(session.committed_observations)
                if row.observation_id == origin
            ),
            None,
        )
        if span is None or source is None or source.request is None:
            return ref
        request = diagnosis_read_key(
            source.request,
            ContextEpochs(
                config_epoch=source.payload.get("config_epoch"),
                state_epoch=source.payload.get("state_epoch"),
            ),
        )
        return repr((request, span.stream, span.start_byte, span.end_byte, span.slice_digest))


    def persist_verification(
        self,
        tx: DomainTransaction,
        checkpoint: EpistemicCommit,
        report: VerificationReport | None,
    ) -> None:
        session = self.runner.session
        if report is not None and report.report_ref:
            session.require_current_read_context(tx, ())
            if self.verifier_access is not None:
                self.verifier_access.commit_staged_spans(
                    tx, {pin.ref for pin in report.material if pin.ref.startswith("span:")},
                )
        checkpoint.validate_commit(tx, report)
        session.persist_budget(tx)

    def capture_checkpoint(
        self,
        termination: Literal[
            "REPORTED",
            "INTERRUPTED",
        ],
    ) -> EpistemicCommit:
        session = self.runner.session
        now = self.host.now()
        return EpistemicCommit(
            assignment=self.assignment,
            task=session.case.task,
            epochs=session.epochs,
            knowledge=tuple(
                KnowledgeProjection.capture(item)
                for item in self.verifier_skills.historical_slices()
            ),
            knowledge_deliveries=tuple(self.knowledge_deliveries),
            visible_observation_refs=tuple(row.observation_id for row in self.visible_rows()),
            communication_sources=(
                combine_source_proofs(tuple(self.actual_source_proofs))
                if self.actual_source_proofs and not self.disclosure_gap else None
            ),
            available_resources={
                key.value: session.budget.remaining(key) for key in session.budget.limits
            },
            committed_at=now,
            termination=termination,
        )

    def commit(self, report: VerificationReport | None, interruption: str | None) -> None:
        session = self.runner.session
        first_handoff = (
            report is not None and report.report_ref is not None
            and not any(row.report_ref for row in session.completed_reports.values())
        )
        checkpoint = self.capture_checkpoint(
            "REPORTED" if report else "INTERRUPTED",
        )

        envelope = None
        action = None
        if report is not None and report.report_ref:
            if not self.request or not report.native_invocation or not report.native_call_id:
                raise ContractViolation("VERIFICATION_REPORT_AUTHORITY_UNAVAILABLE")
            action = CommunicationAction(invocation=report.native_invocation, call_id=report.native_call_id)
            envelope = ReportEnvelope(
                message_id=communication_message_id("REPORT", session.case.case_id, self.request.receiver, action),
                sender=self.request.receiver, receiver=self.request.sender,
                case_ref=self.request.case_ref, task_ref=self.request.task_ref,
                case_revision=session.case.revision, scope_revision=session.scope.revision,
                correlation_ref=self.request.message_id,
                payload=VerificationReportPayload(**report.model_dump()),
            )

        def persist_checkpoint(tx: DomainTransaction) -> None:
            self.persist_verification(tx, checkpoint, report)
            if envelope is not None:
                assert action is not None
                tx.append_communication(envelope, action=action)

        authority = checkpoint.model_dump(mode="json")
        budget_revision = session.budget_revision
        try:
            if report is None:
                session.trace.append(
                    "verification_interrupted",
                    {"assignment_ref": self.assignment.assignment_ref, "goal_id": self.goal.goal_id,
                     "reason_code": interruption},
                    commit=persist_checkpoint,
                    authority=authority,
                )
            else:
                session.trace.append(
                    "verification_report",
                    ({
                        "case_id": report.case_id, "goal_id": report.goal_id, "assignment_ref": report.assignment_ref,
                        "report_ref": report.report_ref, "communication_ref": envelope.message_id,
                        "receiver_ref": envelope.receiver.execution_ref,
                        "target_ref": report.target_ref, "conclusion": report.conclusion,
                        "execution_outcome": report.execution_outcome,
                    } if envelope else report.model_dump(mode="json")),
                    commit=persist_checkpoint, authority=authority,
                )
        except Exception:
            session.budget_revision = budget_revision
            self.planner.finish_batch("VERIFICATION_PERSISTENCE_ERROR")
            self.planner.note_report_settlement(None)
            raise
        self.planner.finish_batch(interruption or "VERIFICATION_TERMINATED")
        self.planner.note_report_settlement(report)
        has_handoff = False
        for row in session.committed_observations:
            if row.request is None or row.request.task_ref != self.assignment.assignment_ref:
                continue
            if self.permits_observation(row) and self.permits_raw(row, "stdout"):
                for raw in row.raw_output_refs:
                    if raw.stream == "stdout" and raw.captured_bytes:
                        session.verification_handoff_windows[row.observation_id, 0, None] = (
                            raw.digest
                        )
                        has_handoff = True
        if self.verifier_access is not None:
            # A report may cite only the tail of a restored capture. Include
            # confirmed surrounding windows too, without widening the report basis.
            if report is not None and report.report_ref:
                for locator, digest in self.verifier_access.confirmed_stdout_locators(
                    set(report.observation_refs),
                ).items():
                    if (locator[0], 0, None) not in session.verification_handoff_windows:
                        session.verification_handoff_windows[locator] = digest
                        has_handoff = True
            self.verifier_access.release_working_set()
        if report is None:
            return
        session.completed_reports[self.goal.goal_id] = report
        committed_knowledge = {
            ("report", report.target_ref, report.conclusion, report.material)
        } if report.report_ref else set()
        settle = partial(
            self.runner.progress.record_progress,
            committed_knowledge=committed_knowledge,
            verification_handoff=first_handoff,
            outcome=report.stop_reason,
        )
        if session.access is not None and has_handoff:
            self.runner.progress.verification_settlement = settle
        else:
            settle()
