"""Run structural scoping passes and commit their handoff to diagnosis."""

from __future__ import annotations

from asyncio import CancelledError
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from time import monotonic

from pydantic import JsonValue

from anthill.case.evidence_access import ACCESS_LIMITS
from anthill.case.inventory import DeviceCapabilityApplicability
from anthill.case.orchestration.context_projector import DiagnosisContextProjector
from anthill.case.orchestration.discovery_update import commit_discovery_update
from anthill.case.orchestration.dynamic_scoping import (
    INITIAL_DIAGNOSIS_READ_RESERVE,
    SCOPING_ROLE,
    InitialScopingLimits,
    build_scoping_result,
    investigate_structure,
    scoping_goal_key,
    validate_scoping_goal,
)
from anthill.case.orchestration.progress import ProgressAndStallTracker
from anthill.case.orchestration.read_coordinator import (
    DiagnosisReadCoordinator,
    _cli_admission_issue,
    _complete_stdout_digest,
)
from anthill.case.orchestration.session import DiagnosisSession
from anthill.case.orchestration.verification_host import VerificationHost
from anthill.case.sqlite_store import DomainTransaction
from anthill.contracts.claims import ObjectRef
from anthill.contracts.context_pack import (
    ContextPack,
    EpochMatch,
    QuestionInvestigationResult,
)
from anthill.contracts.diagnosis import (
    CliReadProposal,
    DiagnosisReadProposal,
    SkillLoadProposal,
)
from anthill.contracts.enums import (
    BudgetResource,
    CaseStatus,
    ObjectType,
    ObservationStatus,
)
from anthill.contracts.errors import (
    BudgetExceeded,
    ContractViolation,
    PermissionDenied,
    UnsupportedCapability,
)
from anthill.contracts.goals import RequestDiscoveryAction, VerificationAssignment
from anthill.contracts.network import READ_CLI
from anthill.contracts.observations import ObservationRecord
from anthill.contracts.paths import PathGoal, PathResult
from anthill.contracts.scoping import (
    ScopingDiscoveryUpdate,
    ScopingGoal,
    ScopingRawCoverage,
    ScopingResult,
    result_candidates,
)
from anthill.diagnosis.agents.structured import StructuredModel
from anthill.diagnosis.general_diagnosis.supervisor import (
    ScopingProposal,
)
from anthill.diagnosis.scoping.agent import ModelScopingAgent
from anthill.knowledge.skills import SkillSessionState
from anthill.network.gateway import GatekeepingReadGateway
from anthill.network.path_reconstruction import reconstruct_path
from anthill.network.relation_projection import RelationProjection, object_within_devices


@dataclass
class ScopingRunner:
    session: DiagnosisSession
    projector: DiagnosisContextProjector
    progress: ProgressAndStallTracker
    read_coordinator: DiagnosisReadCoordinator
    model: StructuredModel
    probe_gw: GatekeepingReadGateway
    initial_limits: InitialScopingLimits | None
    delegated_scoping_seconds: float
    model_calls_remaining: Callable[[], int | None]
    delivered_scoping_id: str | None = None
    previous_delegations: dict[str, tuple[object, ...]] = field(default_factory=dict)

    def scoping_snapshot(
        self,
        goal: PathGoal | None,
        path: PathResult | None = None,
    ) -> tuple[object, ...]:
        session = self.session
        if goal is not None and path is None:
            path = self.projector.query_path(None, goal=goal, seconds=session.read_seconds())
        path_material = (
            path.model_dump_json(
                exclude={
                    "case_revision",
                    "delegation_id",
                    "states_examined",
                }
            )
            if path
            else None
        )
        return (
            session.case.task.revision,
            session.scope.revision,
            session.case_context.revision,
            session.network_context.revision,
            session.epochs.config_epoch,
            session.epochs.state_epoch,
            tuple(row.observation_id for row in session.committed_observations),
            session.active_evidence_ids(),
            tuple(span.span_id for span in session.access.spans()) if session.access else (),
            tuple(
                ref
                for result in self.projector.scoping.history
                for ref, _ in result_candidates(result)
            ),
            path_material,
        )

    async def initialize_scoping(self) -> None:
        session = self.session
        if self.initial_limits is None:
            return
        devices = tuple(
            sorted(d for d in session.scope.observation_targets if session.case.task.can_read(d))
        )[:12]
        if not devices or session.archive_failed:
            session.trace.append(
                "initial_scoping_skipped",
                {
                    "reason": "RAW_OUTPUT_ARCHIVE_FAILED"
                    if session.archive_failed
                    else "NO_SAFE_READ_SCOPE",
                    "scope_revision": session.scope.revision,
                },
            )
            return
        goal = ScopingGoal(
            mode="INITIAL_SCOPE",
            objective="Establish the initial network context for the reported symptoms.",
            known_objects=tuple(
                ObjectRef(object_type=ObjectType.DEVICE, identity={"device": name})
                for name in devices
            ),
            structural_unknowns=(
                "Which observed dependencies and runtime state bear on the reported symptoms?",
            ),
            expected_result="Give a source-backed starting point and identify remaining gaps.",
            boundary_devices=devices,
        )
        allowed = session.case.task.allowed_operations - session.case.task.denied_operations
        readable_operations = allowed & (session.capabilities.operations | {READ_CLI})
        supported = getattr(getattr(self.projector.probe_gw, "_adapter", None), "supported_operations", None)
        if supported is not None:
            readable_operations &= supported
        can_read = (
            self.initial_limits.max_reads > 0
            and session.budget.available(BudgetResource.NETWORK_READ)
            > INITIAL_DIAGNOSIS_READ_RESERVE
            and any(
                session.inventory.device_capabilities.get(device, {}).get(operation)
                is not DeviceCapabilityApplicability.UNSUPPORTED
                for device in devices
                for operation in readable_operations
            )
        )
        if not can_read:
            context = self.projector.pack(goal)
            reusable = (
                any(
                    row.active and row.epoch_match is EpochMatch.MATCH
                    for row in context.evidence_summary
                )
                or any(
                    row.status is ObservationStatus.SUCCEEDED
                    and row.epochs == session.epochs
                    and not row.truncated
                    for row in context.observation_summary
                )
                or bool(context.network_context.relevant_relations)
            )
            if not reusable:
                session.trace.append(
                    "initial_scoping_skipped",
                    {
                        "reason": "NO_SAFE_READ_SCOPE",
                        "scope_revision": session.scope.revision,
                    },
                )
                return
        await _ScopingPass(self, goal, None, self.initial_limits).run()

    async def delegate_scoping(self, proposal: ScopingProposal) -> None:
        session = self.session
        pending, session.pending_scoping = session.pending_scoping, None
        if (
            pending is None
            or pending[1] != session.case.revision
            or any(
                getattr(pending[0], field) != getattr(proposal, field)
                for field in (
                    "objective",
                    "known_objects",
                    "structural_unknowns",
                    "boundary_devices",
                )
            )
        ):
            raise ContractViolation("SCOPING_TURN_NOT_COMMITTED")
        goal = pending[0]
        link = session.question_action
        await _ScopingPass(
            self, goal, pending[2], None,
            gda_reads_blocked=session.gda_read_gate_blocked(session.epistemic.summary().hypotheses),
        ).run()
        if (
            link is not None
            and link.action == "DELEGATE_SCOPING"
            and self.projector.scoping.result is not None
        ):
            related = QuestionInvestigationResult(
                link=link,
                outcome="EXECUTED",
                status=self.projector.scoping.result.outcome,
                error_code=self.projector.scoping.result.stop_reason,
                observation_refs=self.projector.scoping.result.observation_refs,
                evidence_refs=self.projector.scoping.result.evidence_refs,
                span_refs=self.projector.scoping.result.span_refs,
                requires_disposition=True,
            )
            session.trace.append(
                "diagnosis_scoping_feedback",
                {
                    "delegation_id": self.projector.scoping.result.delegation_id,
                    "question_result": related.model_dump(mode="json"),
                },
            )
            session.record_question_result(related)

    async def discover_for_verification(
        self, proposal: RequestDiscoveryAction, assignment: VerificationAssignment, host: VerificationHost,
    ) -> ScopingResult:
        session = self.session
        if assignment.goal.case_id != session.case.case_id:
            raise PermissionDenied("DISCOVER_CASE_MISMATCH")
        host.authorize_turn(assignment)
        session.require_current_model_context()
        devices = frozenset(device.upper() for device in proposal.boundary_devices)
        if not devices <= assignment.granted_scope.devices or any(
            not object_within_devices(obj, devices) for obj in proposal.known_objects
        ):
            raise PermissionDenied("DISCOVER_OUTSIDE_PARENT_SCOPE")
        if (
            host.remaining_budget(assignment).get(BudgetResource.LLM_CALL.value, 0) <= 1
            or session.read_seconds() <= 0
        ):
            raise BudgetExceeded("DISCOVER_PARENT_BUDGET")
        goal = ScopingGoal(
            **proposal.model_dump(exclude={"kind", "boundary_devices", "expected_result"}),
            boundary_devices=tuple(sorted(devices)),
            hypothesis_refs=assignment.goal.hypothesis_refs,
            expected_result=proposal.expected_result or proposal.objective,
        )
        validate_scoping_goal(goal, session.case.task, session.known_hypotheses, set(), set(), set(), None)
        return await _ScopingPass(self, goal, None, None, parent=(assignment, host)).run()

class _ScopingPass:
    def __init__(
        self,
        runner: ScopingRunner,
        goal: ScopingGoal,
        parent_action_id: str | None,
        limits: InitialScopingLimits | None,
        *,
        parent: tuple[VerificationAssignment, VerificationHost] | None = None,
        gda_reads_blocked: bool = False,
    ) -> None:
        self.runner = runner
        self.goal = goal
        self.parent_action_id = parent_action_id
        self.limits = limits
        self.parent = parent
        self.gda_reads_blocked = gda_reads_blocked

    async def run(self) -> ScopingResult:
        session = self.runner.session
        self.delegation_id = f"scoping:{session.case.case_id}:{session.case.revision}"
        self.deadline = monotonic() + (
            self.limits.seconds if self.limits else self.runner.delegated_scoping_seconds
        )

        self.initial_budget = dict(session.budget.used)
        self.initial_parent_usage = self.parent[1].resource_usage(self.parent[0]) if self.parent else {}
        self.boundary_devices = {device.upper() for device in self.goal.boundary_devices}

        authority = self.parent[0].granted_scope if self.parent is not None else session.scope
        self.child_scope = authority.model_copy(update={
            "observation_targets": authority.observation_targets & self.boundary_devices,
            "fault_search_targets": authority.fault_search_targets & self.boundary_devices,
            "frontier_targets": frozenset(),
            "targets": tuple(target for target in authority.targets if target.device in self.boundary_devices),
        })
        self.child_access = session.local_access(
            f"{SCOPING_ROLE}:{self.delegation_id}",
            self.seconds,
            self.goal.path_goal,
            availability=self.scoping_availability if self.limits else None,
            relations=self.relation_projection,
            raw_role="scoping",
            access_budget=(self.parent[1].access_budget(self.parent[0], ACCESS_LIMITS)
                           if self.parent is not None else None),
        )
        if self.child_access is not None:
            self.child_access.permits_observation = self.permits_observation
            self.child_access.topology_devices = lambda: frozenset(self.boundary_devices)
            self.child_access.path_query = self.query_path
        self.initial_relations = {row.relation_id for row in session.network_context.relations}
        initial_spans = (
            {row.span_id for row in self.child_access.spans()} if self.child_access else set()
        )
        self.first_observation = len(session.committed_observations)
        self.child_skills = SkillSessionState(
            registry=session.skill_state.registry,
            platforms=frozenset(
                platform
                for name, platform in getattr(self.runner.probe_gw, "_device_platforms", {}).items()
                if name in self.goal.boundary_devices
            ),
            protocol_domains=frozenset(session.scope.protocol_domains),
            capabilities=session.capabilities,
            allowed_operations=session.case.task.allowed_operations
            - session.case.task.denied_operations,
        )
        self.read_limitations: list[str] = []
        self.delivered_evidence: set[str] = set()
        self.target_epochs = session.epochs

        self.searched_skills: set[str] = set()

        self.audit("scoping_started", {
            "network_revision": session.network_context.revision,
            "primitive": "REQUEST" if self.parent or self.parent_action_id else None,
            "task_type": "DISCOVER",
        })
        try:
            returned, stop_reason, calls = await investigate_structure(
                agent=ModelScopingAgent(self.runner.model),
                delegation_id=self.delegation_id,
                goal=self.goal,
                pack=self.prepare_model_pack,
                read=self.child_read,
                load_skill=self.child_load,
                access=self.child_access,
                budget=session.budget,
                limits=self.limits,
                check_retry=self.check_action_context,
                submit=self.submit_discovery if session.store is not None else None,
                evidence_delivered=self.delivered_evidence.update,
                remaining_calls=(
                    lambda: self.parent_budget(BudgetResource.LLM_CALL) if self.parent else self.runner.model_calls_remaining()
                ),
                seconds=self.seconds,
                audit=self.audit,
                charge_model_call=self.charge_model_call if self.parent else None,
                remaining_reads=(lambda: self.parent_budget(BudgetResource.NETWORK_READ)) if self.parent else None,
                current_read_operations=self.read_operations,
                material_refs=self.material_refs,
            )
        except CancelledError:
            self.audit("scoping_interrupted", {
                "stop_reason": "CANCELLED",
                "committed_discovery_refs": [
                    row.ref for row in session.network_context.discoveries
                    if row.delegation_id == self.delegation_id
                ],
            })
            raise
        observation_ids = {
            row.observation_id for row in session.committed_observations[self.first_observation :]
        }
        new_evidence = tuple(
            row.evidence_id
            for row in session.ledger.active_for_case(session.case.case_id)
            if row.observation_id in observation_ids or row.evidence_id in self.delivered_evidence
        )
        observation_ids.update(
            row.observation_id for ref in self.delivered_evidence
            if (row := session.ledger.get(ref)) is not None
        )
        rows = tuple(
            row for row in session.committed_observations
            if row.observation_id in observation_ids and self.permits_observation(row)
        )
        new_spans = (
            tuple(
                row.span_id for row in self.child_access.spans() if row.span_id not in initial_spans
            )
            if self.child_access
            else ()
        )
        if self.child_access is not None:
            self.child_access.release_working_set()
        discoveries = tuple(
            row for row in self.relation_projection().discoveries
            if row.delegation_id == self.delegation_id
        )
        unresolved_needs = self.unresolved_needs()
        new_relations = tuple(
            row
            for row in session.network_context.relations
            if row.relation_id not in self.initial_relations
        )
        used = {
            resource.value: count - self.initial_budget.get(resource, 0)
            for resource, count in session.budget.used.items()
            if count > self.initial_budget.get(resource, 0)
        }
        if self.parent is not None:
            used = {
                name: value - self.initial_parent_usage.get(name, 0)
                for name, value in self.parent[1].resource_usage(self.parent[0]).items()
                if value > self.initial_parent_usage.get(name, 0)
            }
        remaining = self.runner.model_calls_remaining()
        successor = session.case.advance(CaseStatus.RUNNING)
        result = build_scoping_result(
            delegation_id=self.delegation_id,
            goal=self.goal,
            returned=returned,
            stop_reason=stop_reason,
            model_calls=calls,
            case_revision=successor.revision,
            scope_revision=session.scope.revision,
            network_revision=session.network_context.revision,
            new_relations=new_relations,
            observation_operations={row.observation_id: row.operation for row in rows},
            active_evidence_ids=session.active_evidence_ids(),
            new_evidence=new_evidence,
            new_spans=new_spans,
            budget_used=used,
            allow_raw=session.allow_model_raw_output,
            local_access_available=self.child_access is not None,
            usable_observation_refs=frozenset(
                row.observation_id
                for row in session.committed_observations
                if row.status is ObservationStatus.SUCCEEDED
                and not row.truncated
                and row.payload.get("config_epoch") == session.epochs.config_epoch
                and row.payload.get("state_epoch") == session.epochs.state_epoch
                and (row.operation != READ_CLI or _complete_stdout_digest(row) is not None)
                and row.normalization_status != "FAILED"
                and row.device in self.boundary_devices
                and self.permits_observation(row)
            ),
            read_limitations=tuple(self.read_limitations),
            discoveries=discoveries,
            unresolved_need_refs=unresolved_needs,
        )

        if self.child_access is not None:
            result = result.model_copy(update={
                "scoping_raw_coverage": tuple(
                    ScopingRawCoverage.model_validate(coverage) for ref in result.observation_refs
                    if (coverage := self.child_access.stdout_coverage(ref)) is not None
                    and coverage["unread_ranges"]
                ),
            })

        path_result = None
        if self.goal.path_goal is not None:
            session.refresh_projection_evidence()
            deadline_at = monotonic() + max(0, self.seconds())
            path_result = reconstruct_path(
                self.goal.path_goal,
                self.runner.projector.structural_projection(
                    (), permitted=self.permits_observation,
                    role_access=self.child_access, devices=frozenset(self.boundary_devices),
                ),
                self.runner.projector.current_path_evidence,
                deadline=deadline_at,
            ).model_copy(
                update={
                    "case_revision": successor.revision,
                    "delegation_id": self.delegation_id,
                }
            )
            outcome = (
                "ANSWERED"
                if path_result.completeness == "COMPLETE"
                else "PARTIAL"
                if path_result.paths or result.outcome == "ANSWERED"
                else result.outcome
            )
            result = result.model_copy(
                update={
                    "path_result": path_result,
                    "outcome": outcome,
                    "unresolved": (
                        returned.unresolved
                        if returned and returned.unresolved
                        else ()
                        if outcome == "ANSWERED"
                        else result.unresolved or self.goal.structural_unknowns
                    ),
                }
            )

        cited_spans = set(result.span_refs)

        path_evidence = (
            tuple(
                dict.fromkeys(
                    ref
                    for chain in path_result.paths
                    for hop in chain.hops
                    for ref in hop.evidence_refs
                )
            )
            if path_result is not None
            else ()
        )
        if path_result is not None:
            cited_spans.update(
                ref for chain in path_result.paths for hop in chain.hops for ref in hop.span_refs
            )

        def persist_result(tx: DomainTransaction) -> None:
            tx.replace(successor, session.case.revision)
            session.require_current_read_context(tx, (*result.evidence_refs, *path_evidence))
            if any(tx.span(session.case.case_id, ref) is None for ref in cited_spans):
                raise ContractViolation("SCOPING_SPAN_CONTEXT_CHANGED")
            session.persist_budget(tx)
            if tx.network_view(session.case.case_id).revision != session.network_context.revision:
                raise ContractViolation("SCOPING_NETWORK_CONTEXT_CHANGED")

        if self.parent is not None:
            result = result.model_copy(update={"parent_assignment_ref": self.parent[0].assignment_ref})
        session.trace.append(
            "scoping_result",
            {
                **result.model_dump(mode="json"),
                "parent_action_id": self.parent_action_id,
                "primitive": "REPORT" if self.parent or self.parent_action_id else None,
                "task_type": "DISCOVER",
                "role": SCOPING_ROLE,
                "remaining_llm_calls": remaining,
                "task_revision": session.case.task.revision,
                "epochs": session.epochs.model_dump(mode="json"),
            },
            commit=persist_result,
        )
        session.case = successor
        self.runner.projector.scoping.history.append(result)
        if self.parent is not None:
            return result
        self.runner.projector.scoping.result = result
        self.runner.previous_delegations[scoping_goal_key(self.goal)] = (
            self.runner.scoping_snapshot(self.goal.path_goal, path_result)
        )
        if self.limits is not None:
            return result
        self.runner.progress.record_progress(
            outcome=f"SCOPING_{result.outcome}",
            new_material=bool(
                new_spans
                or new_evidence
                or new_relations
                or discoveries
            ),
        )

        return result

    def parent_budget(self, resource: BudgetResource) -> int:
        assert self.parent is not None
        assignment, host = self.parent
        return host.remaining_budget(assignment).get(resource.value, 0)

    def charge_model_call(self) -> None:
        assert self.parent is not None
        assignment, host = self.parent
        self.runner.session.require_current_model_context()
        host.charge_model_call(assignment)

    def check_action_context(self) -> None:
        session = self.runner.session
        session.require_current_model_context()
        if session.epochs != self.target_epochs:
            raise ContractViolation("SCOPING_EPOCH_CHANGED")
        if self.parent is not None:
            assignment, host = self.parent
            host.authorize_turn(assignment)

    def submit_discovery(
        self, update: ScopingDiscoveryUpdate, delivered: Collection[str],
    ) -> dict[str, JsonValue]:
        try:
            return commit_discovery_update(
                self.runner.session, update, access=self.child_access,
                delivered_evidence=delivered, visible=self.relation_projection().discoveries,
                devices=self.boundary_devices, permits=self.permits_observation,
                delegation_id=self.delegation_id,
            )
        finally:
            if self.child_access is not None:
                self.child_access.discard_assessment_windows()

    def material_refs(self) -> frozenset[str]:
        session = self.runner.session
        permitted = {
            row.observation_id for row in session.committed_observations if self.permits_observation(row)
        }
        evidence = {
            row.evidence_id for row in session.ledger.all_for_case(session.case.case_id)
            if row.observation_id in permitted
        }
        spans = {row.span_id for row in self.child_access.spans(limit=None)} if self.child_access else set()
        return frozenset(permitted | evidence | spans)

    def unresolved_needs(self) -> tuple[str, ...]:
        session = self.runner.session
        resolved = {
            row.content.get("need_ref") for row in self.relation_projection().discoveries
            if row.kind == "NEED_ANSWER" and row.content.get("completeness") == "ANSWERED"
        }
        outside = session.inventory.devices - self.boundary_devices
        return tuple(
            need.need_id for need in session.case_context.needs
            if not need.terminal and need.need_id not in resolved
            and not any(hint.upper() in outside for hint in need.related_object_hints)
        )

    def permits_observation(self, row: ObservationRecord) -> bool:
        if row.device.upper() not in self.boundary_devices or not self.runner.session.permits_relation_source(row):
            return False
        if self.parent is None:
            return True
        assignment, host = self.parent
        return row.request is not None and host.permits_observation(assignment, row.request)

    def query_path(self, requested: PathGoal | None) -> PathResult:
        goal = self.goal.path_goal
        if goal is not None and requested is not None and requested != goal:
            raise ContractViolation("PATH_GOAL_OUTSIDE_DELEGATION")
        selected = goal or requested
        if selected is None:
            raise ContractViolation("PATH_GOAL_REQUIRED")
        return reconstruct_path(
            selected, self.relation_projection(), self.runner.projector.current_path_evidence,
            deadline=monotonic() + max(0, self.seconds()),
        ).model_copy(update={"case_revision": self.runner.session.case.revision})

    def relation_projection(self) -> RelationProjection:
        return self.runner.projector.structural_projection(
            (), permitted=self.permits_observation, role_access=self.child_access,
            devices=frozenset(self.boundary_devices),
        )

    def seconds(self) -> float:
        session = self.runner.session
        seconds = min(self.deadline - monotonic(), session.read_seconds())
        if self.parent is not None:
            assignment, host = self.parent
            seconds = min(seconds, host.remaining_seconds(assignment))
        return seconds

    def scoping_availability(self, resource: BudgetResource) -> int:
        session = self.runner.session
        assert self.limits is not None
        available = session.budget.available(resource)
        reserve = min(ACCESS_LIMITS.get(resource, 0) // 4, available)
        used = session.budget.used.get(resource, 0) - self.initial_budget.get(resource, 0)
        local = {
            BudgetResource.EVIDENCE_ACCESS: self.limits.max_accesses,
            BudgetResource.MODEL_RAW_BYTES: self.limits.max_raw_bytes,
        }.get(resource, available)
        return max(0, min(available - reserve, local - used))

    def audit(self, kind: str, details: dict[str, JsonValue]) -> None:
        session = self.runner.session
        session.trace.append(
            kind,
            {
                **details,
                "case_id": session.case.case_id,
                "case_revision": session.case.revision,
                "role": SCOPING_ROLE,
                "delegation_id": self.delegation_id,
                "parent_action_id": self.parent_action_id,
                "parent_assignment_ref": self.parent[0].assignment_ref if self.parent else None,
                "task_revision": session.case.task.revision,
                "scope_revision": session.scope.revision,
            },
        )

    def prepare_model_pack(self) -> ContextPack:
        self.runner.session.refresh_projection_evidence()
        return self.child_pack(take_skill_feedback=True)

    def read_operations(self) -> dict[str, list[str]]:
        session = self.runner.session
        allowed = session.case.task.allowed_operations - session.case.task.denied_operations
        supported = getattr(getattr(self.runner.projector.probe_gw, "_adapter", None), "supported_operations", None)
        if supported is not None:
            allowed &= supported
        parent_targets = None
        if self.parent is not None:
            assignment, host = self.parent
            parent_targets = host.executable_read_targets(
                assignment, cli_candidates=self.runner.probe_gw.cli_command_examples,
                admit_cli=self.runner.probe_gw.admit_cli_request,
                require_network_view=session.require_available_network_view,
            )
            allowed &= parent_targets.keys()
        return {
            device: sorted(
                operation
                for operation in allowed & (session.capabilities.operations | {READ_CLI})
                if session.inventory.device_capabilities.get(device, {}).get(operation)
                is not DeviceCapabilityApplicability.UNSUPPORTED
                and (parent_targets is None or any(
                    row["device"] == device for row in parent_targets[operation]
                ))
            )
            for device in sorted(self.boundary_devices & session.inventory.devices)
            if session.case.task.can_read(device)
        }

    def child_pack(self, *, take_skill_feedback: bool = False) -> ContextPack:
        session = self.runner.session
        observed = {
            row.observation_id for row in session.committed_observations[self.first_observation :]
        }
        context = self.runner.projector.pack(
            self.goal,
            relation_refs=tuple(
                row.relation_id
                for row in session.network_context.relations
                if row.relation_id not in self.initial_relations
            ),
            evidence_refs=tuple(
                row.evidence_id
                for row in session.ledger.active_for_case(session.case.case_id)
                if row.observation_id in observed
            ),
            skills=self.child_skills,
            role_access=self.child_access,
            take_skill_feedback=take_skill_feedback,
            scope=self.child_scope,
            permitted=self.permits_observation,
        )
        executable = self.read_operations()
        replay = self.runner.projector.replay_commands(
            {device for device, ops in executable.items() if READ_CLI in ops}, cli_allowed=True,
        )
        return context.model_copy(
            update={
                "retained_spans": self.child_access.spans() if self.child_access else (),
                "available_capabilities": tuple(
                    row
                    for row in context.available_capabilities
                    if any(row.operation in operations for operations in executable.values())
                ),
                "authorized_investigation": {
                    **({"static_replay": replay} if replay is not None else {}),
                    "network_read_operations_by_device": executable,
                    "network_view_capabilities": session.network_view_capabilities(self.permits_observation),
                    "allowed_config_sections": sorted(session.case.task.allowed_config_sections),
                    "denied_config_sections": sorted(session.case.task.denied_config_sections),
                },
            }
        )

    async def child_read(
        self,
        read: DiagnosisReadProposal | CliReadProposal,
        allow_new_read: bool,
    ) -> tuple[bool, JsonValue | None] | tuple[bool, JsonValue | None, str]:
        session = self.runner.session
        context = self.child_pack()
        evidence_refs = read.evidence_refs if isinstance(read, DiagnosisReadProposal) else ()
        try:
            operation = read.operation if isinstance(read, DiagnosisReadProposal) else READ_CLI
            if operation not in self.read_operations().get(read.device.upper(), ()):
                raise PermissionDenied("DISCOVER_OPERATION_NOT_AUTHORIZED")
            if self.gda_reads_blocked:
                raise PermissionDenied("GDA_READS_AWAIT_FIRST_HANDOFF")
            if isinstance(read, DiagnosisReadProposal):
                if read.operation == READ_CLI:
                    raise ContractViolation("USE_READ_CLI_FOR_COMMAND")
                admitted = self.runner.read_coordinator.prepare_read(
                    read,
                    context,
                    set(),
                    self.seconds(),
                    role=SCOPING_ROLE,
                    task_ref=self.delegation_id,
                    available_reads=self.parent_budget(BudgetResource.NETWORK_READ) if self.parent else None,
                )
            else:
                admitted = self.runner.read_coordinator.prepare_cli_read(
                    read,
                    set(),
                    self.seconds(),
                    role=SCOPING_ROLE,
                    task_ref=self.delegation_id,
                )
            if self.parent is not None:
                assignment, host = self.parent
                host.authorize_turn(assignment)
                if not host.permits_acquisition(assignment, admitted.request):
                    raise PermissionDenied("DISCOVER_READ_OUTSIDE_PARENT_SCOPE")
        except (
            BudgetExceeded,
            ContractViolation,
            PermissionDenied,
            UnsupportedCapability,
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
            return False, {
                "stage": "HOST_ADMISSION",
                "code": "SCOPING_NETWORK_READ_LIMIT",
                "reason": "SCOPING_NETWORK_READ_LIMIT",
            }
        successor = session.case.advance(CaseStatus.RUNNING)

        def reserve(tx: DomainTransaction) -> None:
            tx.replace(successor, session.case.revision)
            session.require_current_read_context(tx, evidence_refs)
            if admitted.reused_from is None and self.parent is None:
                session.budget.reserve(admitted.lease, {BudgetResource.NETWORK_READ: 1})
            session.persist_budget(tx)

        if session.store is None and admitted.reused_from is None and self.parent is None:
            session.budget.reserve(admitted.lease, {BudgetResource.NETWORK_READ: 1})
        session.trace.append(
            "scoping_read_admitted",
            {
                "request": admitted.request.model_dump(mode="json"),
                "purpose": read.purpose,
                "evidence_refs": list(evidence_refs),
                "hypothesis_refs": list(read.hypothesis_refs),
                "case_revision": successor.revision,
                "delegation_id": self.delegation_id,
                "parent_action_id": self.parent_action_id,
                "role": SCOPING_ROLE,
            },
            commit=reserve,
        )
        session.case = successor
        if self.parent is not None and admitted.reused_from is None:
            assignment, host = self.parent
            host.charge_read(
                assignment, admitted.request.model_copy(update={"task_ref": assignment.assignment_ref}),
            )
        previously_known = self.runner.progress.trusted_context(
            permitted=self.permits_observation, relations=self.relation_projection(),
        )
        fresh_raw = await self.runner.read_coordinator.commit_read(
            admitted, SCOPING_ROLE, self.seconds(),
            assignment=self.parent[0] if self.parent else None,
            host=self.parent[1] if self.parent else None,
        )
        if session.archive_failed:
            return False, {
                "stage": "HOST_ADMISSION",
                "code": "RAW_OUTPUT_ARCHIVE_FAILED",
                "reason": "RAW_OUTPUT_ARCHIVE_FAILED",
            }
        assert session.read_feedback is not None
        observation = next(
            (
                row
                for row in reversed(session.committed_observations)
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
            self.read_limitations.append(reason)
            return False, {
                "stage": "HOST_ADMISSION",
                "code": reason.partition(":")[0],
                "reason": reason,
            }
        if observation.operation == READ_CLI and not any(
            ref.stream == "stdout" and ref.captured_bytes for ref in observation.raw_output_refs
        ):
            self.read_limitations.append("RAW_CLI_EMPTY_STDOUT")
        return (
            fresh_raw
            or bool(self.runner.progress.trusted_context(
                permitted=self.permits_observation, relations=self.relation_projection(),
            ) - previously_known),
            None,
            observation.observation_id,
        )

    def child_load(self, proposal: SkillLoadProposal) -> tuple[bool, str | None]:
        session = self.runner.session
        before = {self.child_skills.canonical_ref(item) for item in self.child_skills.slices()[0]}
        status = session.load_skill(
            proposal,
            self.child_skills,
            (),
            self.child_access.actor
            if self.child_access
            else f"{SCOPING_ROLE}:{self.delegation_id}",
        )
        if status in {"LOADED", "REUSED"}:
            after = {
                self.child_skills.canonical_ref(item) for item in self.child_skills.slices()[0]
            }
            return bool(after - before), None
        if status == "CATALOG_SEARCHED" and proposal.query is not None:
            query = proposal.query.casefold().strip()
            fresh = query not in self.searched_skills
            self.searched_skills.add(query)
            return fresh, None
        return False, status
