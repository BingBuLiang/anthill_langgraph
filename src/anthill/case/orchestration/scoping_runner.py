"""Run structural scoping passes and commit their handoff to diagnosis."""

from __future__ import annotations

from asyncio import CancelledError
from collections import defaultdict, deque
from collections.abc import Callable, Collection
from copy import deepcopy
from dataclasses import dataclass, field
from hashlib import sha256
from json import dumps, loads
from time import monotonic

from pydantic import JsonValue

from anthill.case.budget import wire_balance
from anthill.case.context_pack import _epoch_match
from anthill.case.evidence_access import ACCESS_LIMITS
from anthill.case.inventory import DeviceCapabilityApplicability
from anthill.case.orchestration.context_projector import DiagnosisContextProjector
from anthill.case.orchestration.diagnosis_read import diagnosis_read_key
from anthill.case.orchestration.dynamic_scoping import (
    RESULT_RELATION_LIMIT,
    SCOPING_ROLE,
    ScopingLimits,
    build_scoping_result,
    investigate_structure,
    scoping_goal_key,
    validate_scoping_goal,
)
from anthill.case.orchestration.history_authority import bind_disclosed_sources
from anthill.case.orchestration.progress import ProgressAndStallTracker
from anthill.case.orchestration.read_coordinator import (
    DiagnosisReadCoordinator,
    _cli_admission_issue,
    _complete_stdout_digest,
)
from anthill.case.orchestration.session import DiagnosisSession
from anthill.case.orchestration.topology_update import commit_topology_update
from anthill.case.orchestration.verification_admission import observation_target
from anthill.case.orchestration.verification_host import VerificationHost
from anthill.case.references import canonical_ref, topology_version
from anthill.case.sqlite_store import DomainTransaction
from anthill.contracts.claims import ObjectRef
from anthill.contracts.context_pack import (
    ContextPack,
    EpochMatch,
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
    DomainError,
    PermissionDenied,
    UnsupportedCapability,
)
from anthill.contracts.goals import RequestDiscoveryAction, VerificationAssignment
from anthill.contracts.network import READ_CLI, ReadRequest
from anthill.contracts.observations import ObservationRecord, OutputStream
from anthill.contracts.paths import PathQuery, PathResult
from anthill.contracts.scopes import InvestigationScope, ScopeReadiness
from anthill.contracts.scoping import (
    ScopingGoal,
    ScopingRawCoverage,
    ScopingResult,
    ScopingTopologyUpdate,
    TopologyEdgeDetail,
)
from anthill.contracts.topology_update import StructuralAssertion
from anthill.diagnosis.agents.structured import StructuredModel
from anthill.diagnosis.general_diagnosis.supervisor import (
    ScopingProposal,
)
from anthill.diagnosis.scoping.agent import ModelScopingAgent
from anthill.evidence.ledger import InvalidationKind, source_observation_ids
from anthill.knowledge.skills import SkillSessionState, evaluate_applicability
from anthill.network.cli_topology import source_locator
from anthill.network.context import TopologyPool, semantic_attributes
from anthill.network.gateway import GatekeepingReadGateway
from anthill.network.path_reconstruction import reconstruct_path
from anthill.network.raw_outputs import RawOutputError
from anthill.network.topology_query import (
    TopologySelection, object_within_devices, original_report_proof,
)


def _initial_handoff_refs(
    graph: TopologyPool,
    candidates: Collection[str],
    current: Collection[str],
    goal: ScopingGoal,
    footprint: Collection[str],
    committed: Collection[str],
    delivered: Collection[str],
    *, task_edges: tuple[TopologyEdgeDetail, ...] = (),
    focus_nodes: Collection[str] = (), research: bool = False,
) -> tuple[str, ...]:
    """Select complete relationship bundles from the current authorized projection."""
    nodes = graph.nodes.keys() & current
    edges = {
        ref: edge for ref, edge in graph.edges.items()
        if ref in candidates and ref in current and all(node in nodes for node in edge.node_refs)
    }
    anchors = {graph.node_id(obj) for obj in goal.known_objects} & nodes
    seed_devices = set(goal.boundary_devices)
    focus = set(footprint)
    devices = {ref: graph.nodes[ref].object.identity.get("device") for ref in nodes}

    # This is distance in the accepted relationship set for selection priority,
    # not adjacency, forwarding, or a claim that a path exists.
    neighbors: dict[str, set[str]] = defaultdict(set)
    for edge in edges.values():
        if isinstance(edge.target, str):
            neighbors[edge.source].add(edge.target)
            neighbors[edge.target].add(edge.source)
    distance = dict.fromkeys(
        (ref for ref, device in devices.items() if device in seed_devices or ref in anchors), 0,
    )
    queue = deque(distance)
    while queue:
        ref = queue.popleft()
        for next_ref in neighbors[ref]:
            if next_ref not in distance:
                distance[next_ref] = distance[ref] + 1
                queue.append(next_ref)

    selected: dict[str, None] = {}

    def take(bundle: tuple[str, ...]) -> None:
        missing = tuple(ref for ref in dict.fromkeys(bundle) if ref not in selected)
        if research or len(selected) + len(missing) <= RESULT_RELATION_LIMIT:
            selected.update(dict.fromkeys(missing))

    # Use the same current, task-relative rows as the Workbench. A reported
    # target needs no fictional canonical owner. A resolved interpretation
    # also carries its present binding(s) and their real endpoint identities.
    for detail in task_edges:
        ref = detail.id
        if ref not in edges:
            continue
        related = tuple(dict.fromkeys((ref, *detail.binding_refs, *((detail.resolves,) if detail.resolves else ()))))
        if any(key not in current or key not in graph.edges
               or any(node not in nodes for node in graph.edges[key].node_refs) for key in related):
            continue
        take(tuple(value for key in related for value in (key, *graph.edges[key].node_refs)))
    if research:
        for ref in sorted((anchors | set(focus_nodes) | set(committed)) & nodes & candidates,
                          key=graph.semantic_key):
            take((ref,))
        return tuple(selected)

    def edge_rank(ref: str) -> tuple:
        edge = edges[ref]
        return (
            ref not in goal.relation_refs,
            min(distance.get(node, len(nodes)) for node in edge.node_refs),
            all(devices[node] not in focus for node in edge.node_refs),
            ref not in committed,
            ref not in delivered,
            graph.semantic_key(ref),
        )

    pertinent = (
        ref for ref, edge in edges.items()
        if ref in goal.relation_refs or any(
            node in distance or devices[node] in focus for node in edge.node_refs
        )
    )
    for ref in sorted(pertinent, key=edge_rank):
        edge = edges[ref]
        take((ref, *edge.node_refs))
    for ref in sorted(nodes.intersection(candidates),
                      key=lambda ref: (ref not in anchors, devices[ref] not in seed_devices,
                                       devices[ref] not in focus, graph.semantic_key(ref))):
        take((ref,))
    return tuple(selected)


@dataclass
class ScopingRunner:
    session: DiagnosisSession
    projector: DiagnosisContextProjector
    progress: ProgressAndStallTracker
    read_coordinator: DiagnosisReadCoordinator
    model: StructuredModel
    probe_gw: GatekeepingReadGateway
    initial_limits: ScopingLimits
    delegated_limits: ScopingLimits
    model_calls_remaining: Callable[[], int | None]
    scoping_only: bool = False
    delivered_scoping_id: str | None = None
    previous_delegations: dict[str, tuple[object, ...]] = field(default_factory=dict)

    def scoping_snapshot(self) -> tuple[object, ...]:
        session = self.session
        return (
            session.case.task.revision,
            session.scope.revision,
            sha256(dumps(
                self.projector.read_relation_projection().citation_basis(), sort_keys=True,
            ).encode()).hexdigest(),
            session.epochs.config_epoch,
            session.epochs.state_epoch,
            tuple(row.observation_id for row in session.committed_observations),
            session.active_evidence_ids(),
            tuple(span.span_id for span in session.access.spans()) if session.access else (),
        )

    async def initialize_scoping(self) -> ScopingResult:
        session = self.session
        devices = tuple(sorted(
            session.scope.observation_targets & session.inventory.devices
            & session.case.task.readable_devices
        ))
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
        return await _ScopingPass(self, goal, None, self.initial_limits).run()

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
        await _ScopingPass(
            self, goal, pending[2], self.delegated_limits,
        ).run()
    async def discover_for_verification(
        self, proposal: RequestDiscoveryAction, assignment: VerificationAssignment, host: VerificationHost,
        *, parent_call: tuple[str, str],
        permits_raw: Callable[[ObservationRecord, OutputStream], bool],
        permits_observation: Callable[[ObservationRecord], bool],
    ) -> ScopingResult:
        session = self.session
        if assignment.goal.case_id != session.case.case_id:
            raise PermissionDenied("DISCOVER_CASE_MISMATCH")
        host.authorize_turn(assignment)
        session.require_current_model_context()
        devices = frozenset(device.upper() for device in proposal.boundary_devices)
        if not devices <= host.investigation_scope(assignment).devices or any(
            not object_within_devices(obj, devices) for obj in proposal.known_objects
        ):
            raise PermissionDenied("DISCOVER_OUTSIDE_PARENT_SCOPE")
        if (
            host.remaining_budget(assignment).get(BudgetResource.LLM_CALL.value, 0)
            <= dict(self.delegated_limits.parent_reserve).get(BudgetResource.LLM_CALL, 0)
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
        return await _ScopingPass(self, goal, None, self.delegated_limits, parent=(assignment, host),
            parent_call=parent_call, permits_parent_raw=permits_raw,
            permits_parent_observation=permits_observation).run()

class _ScopingPass:
    def __init__(
        self,
        runner: ScopingRunner,
        goal: ScopingGoal,
        parent_action_id: str | None,
        limits: ScopingLimits,
        *,
        parent: tuple[VerificationAssignment, VerificationHost] | None = None,
        parent_call: tuple[str, str] | None = None,
        permits_parent_raw: Callable[[ObservationRecord, OutputStream], bool] | None = None,
        permits_parent_observation: Callable[[ObservationRecord], bool] | None = None,
    ) -> None:
        self.runner = runner
        self.goal = goal
        self.parent_action_id = parent_action_id
        self.limits = limits
        self.parent = parent
        self.parent_call = parent_call
        self.permits_parent_raw = permits_parent_raw
        self.permits_parent_observation = permits_parent_observation
        self.initial = goal.mode == "INITIAL_SCOPE"
        self.case_reserve = (
            {} if parent or (self.initial and runner.scoping_only) else dict(limits.case_reserve)
        )
        self.parent_reserve = dict(limits.parent_reserve) if parent else {}

    async def run(self) -> ScopingResult:
        session = self.runner.session
        self.delegation_id = f"scoping:{session.case.case_id}:{session.case.revision}"
        if self.parent is not None:
            if not self.parent_call or not all(self.parent_call):
                raise ContractViolation("SCOPING_PARENT_CALL_REQUIRED")
            # A verifier may issue more than one accepted request at the same
            # Case revision. Its real action, not the revision alone, owns this child.
            identity = dumps([self.parent[0].assignment_ref, *self.parent_call], separators=(",", ":"))
            self.delegation_id += f":{sha256(identity.encode()).hexdigest()[:32]}"
        actor = f"{SCOPING_ROLE}:{self.delegation_id}"
        archive = None
        if not self.initial and session.store is not None:
            create_archive = getattr(self.runner.model, "grouped_interaction_archive", None)
            if create_archive is not None:
                archive = create_archive(SCOPING_ROLE, actor)
        self.deadline = None if self.limits.seconds is None else monotonic() + self.limits.seconds
        self.initial_budget = dict(session.budget.used)
        self.initial_parent_usage = self.parent[1].resource_usage(self.parent[0]) if self.parent else {}
        authorized = session.readable_devices()
        authority = (
            self.parent[1].investigation_scope(self.parent[0]) if self.parent
            else session.delegation_authority()
        )
        self.boundary_devices = authorized if self.initial else (
            authorized & authority.observation_targets
            & {device.upper() for device in self.goal.boundary_devices}
        )
        self.child_access = session.local_access(
            actor,
            self.seconds,
            availability=self.scoping_availability,
            permits_raw=self.permits_parent_raw,
            relations=self.relation_projection,
            raw_role="scoping",
            raw_turn_bytes=self.limits.working_set_bytes,
            access_budget=(self.parent[1].access_budget(self.parent[0], ACCESS_LIMITS)
                           if self.parent is not None else None),
        )
        if self.child_access is not None:
            self.child_access.permits_observation = self.permits_observation
            self.child_access.topology_devices = lambda: frozenset(self.boundary_devices)
            self.child_access.replay_commands = lambda device: (
                self.runner.projector.exact_replay_commands(device, self.permits_catalog_request)
            )
            self.child_access.path_query = self.query_path
            self.child_access.topology_query_stamp = lambda: self.runner.projector.topology_query_stamp(
                self.child_access, self.permits_observation,
            )
        self.initial_topology = session.network_context.fingerprints()
        self.topology_refs: set[str] = set()
        self.delivered_topology: set[str] = set()
        self.queried_topology: set[str] = set()
        self._removal_event: tuple[int, dict, dict] | None = None
        initial_spans = (
            {row.span_id for row in self.child_access.spans()} if self.child_access else set()
        )
        self.first_observation = len(session.committed_observations)
        self.child_skills = SkillSessionState(
            registry=session.skill_state.registry,
            platforms=frozenset(
                platform
                for name, platform in getattr(self.runner.probe_gw, "_device_platforms", {}).items()
                if name in self.boundary_devices
            ),
            protocol_domains=frozenset(session.scope.protocol_domains),
            capabilities=session.capabilities,
            allowed_operations=session.case.task.allowed_operations
            - session.case.task.denied_operations,
        )
        self.read_limitations: list[str] = []
        self.delivered_evidence: set[str] = set()
        self.target_epochs = session.epochs

        self.audit("scoping_started", {
            "primitive": "REQUEST" if self.parent or self.parent_action_id else None,
            "task_type": "DISCOVER",
        })
        try:
            block = self.initial_block()
            if not block and not self.initial and session.store is not None and archive is None:
                block = "SCOPING_INTERACTION_RECORD_FAILED"
            if block:
                returned, stop_reason, calls, trigger = None, block, 0, None
            else:
                returned, stop_reason, calls, trigger = await investigate_structure(
                    agent=ModelScopingAgent(self.runner.model, initial_assertions=self.initial),
                    delegation_id=self.delegation_id,
                    goal=self.goal,
                    pack=self.prepare_model_pack,
                    project=self.model_input,
                    read=self.child_read,
                    load_skill=self.child_load,
                    access=self.child_access,
                    check_retry=self.check_action_context,
                    submit=self.submit_topology if not self.initial and session.store is not None else None,
                    prepare_assertions=self.prepare_assertions if self.initial and session.store is not None else None,
                    evidence_delivered=self.delivered_evidence.update,
                    available=self.scoping_availability,
                    seconds=self.seconds,
                    audit=self.audit,
                    charge_model_call=self.charge_model_call if self.parent else None,
                    current_read_operations=self.read_operations,
                    material_refs=self.material_refs,
                    topology_delivered=self.delivered_topology.update,
                    named_topology=lambda ref: self.queried_topology.add(canonical_ref(ref)),
                    research_topology=self.initial and self.limits.max_calls is None,
                    knowledge_delivered=self.child_skills.confirm_delivery,
                    semantic_state=self.semantic_state,
                    material_identity=self.material_identity,
                    original_task=session.case.task.question if self.initial else None,
                    bind_history_authority=self.bind_history_authority if self.initial else None,
                    delegated_archive=archive,
                    removal_feedback=None if self.initial else self.committed_removal_feedback,
                    bind_delegated_history=(
                        None if self.initial else self.bind_delegated_history
                    ),
                )
        except CancelledError:
            if self.child_access is not None:
                self.child_access.release_working_set()
            self.audit("scoping_interrupted", {
                "stop_reason": "CANCELLED",
                "committed_topology_refs": sorted(self.topology_refs),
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
        delivered_material = (
            self.delivered_material_observation() if returned is not None else None
        )
        if delivered_material is not None:
            observation_ids.add(delivered_material)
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
        visible = self.relation_projection()
        refs = visible.citation_basis().keys()
        changed = {
            ref for ref, fingerprint in session.network_context.fingerprints().items()
            if self.initial_topology.get(ref) != fingerprint
        }
        handoff_topology = (self.topology_refs | changed | self.delivered_topology) & refs
        relevant_topology = bool(
            self.topology_refs & refs or self.delivered_topology & refs or changed & refs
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
        successor = session.case
        research_topology = self.initial and self.limits.max_calls is None
        handoff_view = self.child_pack().topology if research_topology else None
        result = build_scoping_result(
            delegation_id=self.delegation_id,
            goal=self.goal,
            returned=returned,
            stop_reason=stop_reason,
            return_trigger=trigger,
            model_calls=used.get(BudgetResource.LLM_CALL.value, 0),
            case_revision=successor.revision,
            scope_revision=session.scope.revision,
            topology_refs=(
                _initial_handoff_refs(
                    session.network_context, handoff_topology, refs, self.goal,
                    session.scope.observation_targets, self.topology_refs, self.delivered_topology,
                    task_edges=handoff_view.edges if handoff_view else (),
                    focus_nodes=tuple(node.id for node in handoff_view.nodes) if handoff_view else (),
                    research=research_topology,
                )
                if self.initial
                else tuple(sorted(handoff_topology, key=session.network_context.semantic_key))
            ),
            relevant_topology=relevant_topology,
            research_topology=research_topology,
            observation_operations={row.observation_id: row.operation for row in rows},
            new_evidence=new_evidence,
            new_spans=new_spans,
            budget_used=used,
            allow_raw=session.allow_model_raw_output,
            local_access_available=self.child_access is not None,
            read_limitations=tuple(self.read_limitations),
            delivered_material=delivered_material is not None,
        )

        if self.child_access is not None:
            result = result.model_copy(update={
                "scoping_raw_coverage": tuple(
                    ScopingRawCoverage.model_validate(coverage) for ref in result.observation_refs
                    if (coverage := self.child_access.stdout_coverage(ref)) is not None
                    and coverage["unread_ranges"]
                ),
            })

        def persist_result(tx: DomainTransaction) -> None:
            if tx.get(session.case.case_id) != session.case:
                raise ContractViolation("MODEL_CASE_CONTEXT_CHANGED")
            session.require_current_read_context(tx, result.evidence_refs)
            if any(tx.span(session.case.case_id, ref, include_delivered=True) is None for ref in result.span_refs):
                raise ContractViolation("SCOPING_SPAN_CONTEXT_CHANGED")
            session.persist_budget(tx)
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
                "remaining_llm_calls": wire_balance(remaining) if remaining is not None else None,
                "handoff_mode": (
                    "HOST_ASSISTED_RETURN" if stop_reason == "RETURN_RESULT_ASSISTED"
                    else "AUTONOMOUS_RETURN" if returned is not None
                    else "HOST_FORCED_STOP"
                ),
                "task_revision": session.case.task.revision,
                "epochs": session.epochs.model_dump(mode="json"),
            },
            commit=persist_result,
        )
        session.case = successor
        if self.parent is not None:
            return result
        self.runner.projector.scoping.result = result
        self.runner.previous_delegations[scoping_goal_key(self.goal)] = self.runner.scoping_snapshot()
        if self.initial:
            session.skill_state.reuse_confirmed(self.child_skills)
            return result
        self.runner.progress.record_progress(
            outcome=f"SCOPING_{result.outcome}",
            new_material=bool(
                new_spans
                or new_evidence
                or changed
                or self.topology_refs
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
        if self.child_access is not None and self.child_access.allow_text != session.allow_model_raw_output:
            raise PermissionDenied("MODEL_WIRE_RAW_POLICY_CHANGED")
        if session.epochs != self.target_epochs:
            raise ContractViolation("SCOPING_EPOCH_CHANGED")
        if self.parent is not None:
            assignment, host = self.parent
            host.authorize_turn(assignment)

    def bind_delegated_history(
        self, payload: dict, results: tuple[dict, ...],
        on_archive_error: Callable[[str, OutputStream, str, RawOutputError], None],
    ) -> Callable[[], None]:
        authorize_sources = bind_disclosed_sources(
            self.runner.session, payload, results,
            permitted=self.permits_observation, relations=self.relation_projection,
            access=self.child_access, skills=self.child_skills, on_archive_error=on_archive_error,
        )

        def authorize() -> None:
            self.check_action_context()
            authorize_sources()

        return authorize

    def bind_history_authority(self, messages: list[dict]) -> Callable[[], None]:
        """Bind actual disclosures to current source identities, not old delivery grants."""
        session = self.runner.session
        task = session.case.task
        epochs = session.epochs
        scope = session.delegation_authority()
        access = self.child_access
        inventory = session.inventory
        policy = session.allow_model_raw_output
        observations: set[str] = set()
        evidence: set[str] = set()
        topology: dict[str, list[dict]] = {}
        skills: set[tuple[str, str, str]] = set()
        raw: set[tuple[str, str, str]] = set()
        referenced_archives: set[tuple[str, str, str]] = set()
        topology_raw_sources: set[str] = set()
        topology_observations: set[str] = set()
        path_sources: set[str] = set()
        inventory_bound = False
        verified_raw: dict[tuple[str, str, str], tuple[int, ...]] = {}

        def scan(obj: object, structure: bool = False) -> None:
            if isinstance(obj, list):
                for member in obj:
                    scan(member, structure)
            elif isinstance(obj, dict):
                if isinstance(ref := obj.get("observation_id"), str):
                    observations.add(ref)
                    for row in (obj, *obj.get("raw_output_refs", ())):
                        digest = row.get("blob_digest", row.get("digest"))
                        if isinstance(digest, str) and row.get("stream") in ("stdout", "stderr"):
                            raw.add((ref, row["stream"], digest))
                if isinstance(ref := obj.get("evidence_id"), str) and obj.get("fact"):
                    evidence.add(ref)
                if isinstance(ref := obj.get("id"), str) and structure:
                    topology.setdefault(ref, []).append(obj)
                if obj.get("outcome") in ("WRITTEN", "ALREADY_EXISTS") and isinstance(obj.get("index"), int):
                    for ref in obj.get("refs", ()):
                        if isinstance(ref, str) and ref.startswith(("topology:node:", "topology:edge:")):
                            topology.setdefault(ref, [])
                if obj.get("operation") == "query_topology" and isinstance(path := obj.get("path_result"), dict):
                    # Gap references are not positive support. Bind the
                    # actual committed sources asserted by disclosed hops.
                    related = path.get("related_route_segments", ())
                    for segment in related:
                        predecessor = segment["after_report_ref"]
                        topology.setdefault(predecessor, [])
                        for ref in segment["ingress_binding_refs"]:
                            topology.setdefault(ref, []).append({
                                "resolves": predecessor, "target_object": segment["ingress_endpoint"],
                            })
                    for candidate in (
                        *path.get("route_candidates", ()), *(segment["candidate"] for segment in related),
                    ):
                        report = topology.setdefault(candidate["report_ref"], [])
                        if candidate["resolution"] == "RESOLVED":
                            report.append({
                                "reported_target": candidate["report"],
                                "target_object": candidate["resolved_endpoint"],
                                "binding_refs": candidate["binding_refs"],
                            })
                        for ref in candidate.get("binding_refs", ()):
                            topology.setdefault(ref, [])
                        observations.update(candidate.get("observation_refs", ()))
                    for candidate in path.get("paths", ()):
                        for hop in candidate.get("hops", ()):
                            path_sources.update(
                                ref for field in ("material_refs", "observation_refs",
                                                  "evidence_refs", "span_refs", "alias_refs")
                                for ref in hop.get(field, ())
                            )
                if all(isinstance(obj.get(key), str)
                       for key in ("skill_id", "section_id", "content_digest")):
                    skills.add((obj["skill_id"], obj["section_id"], obj["content_digest"]))
                for key, value in obj.items():
                    if key != "text":
                        scan(value, structure or key in {"topology", "committed_parser_updates"}
                             or obj.get("operation") == "query_topology" and key in {
                                 "node", "edge", "nodes", "edges", "devices", "references"
                             })

        disclosed_messages = [loads(message["content"]) for message in messages]
        for message in disclosed_messages:
            scan(message)

        def current_material() -> tuple[dict, dict, dict, set]:
            if session.store is not None:
                with session.store.transaction(write=False) as tx:
                    observation_rows = {ref: tx.observation(session.case.case_id, ref) for ref in observations}
                    records = tx.evidence(session.case.case_id, include_invalid=True) if evidence else ()
                    facts = {}
                    for row in records:
                        if row.evidence_id not in evidence:
                            continue
                        if any(event.kind is not InvalidationKind.SUPERSEDED
                               for event in tx.invalidations(session.case.case_id, row.evidence_id)):
                            continue
                        origin = tx.observation(session.case.case_id, row.observation_id)
                        if origin is None or not self.permits_observation(origin):
                            continue
                        # Projected normalized facts must still resolve to the
                        # same original archive, even if a newer fact is current.
                        digest = row.fact.get("stdout_digest") or row.fact.get("archive_digest")
                        if digest is not None:
                            referenced_archives.add((origin.observation_id, "stdout", digest))
                        facts[row.evidence_id] = (row, origin)
            else:
                observation_rows = {row.observation_id: row for row in session.committed_observations}
                facts = {
                    row.evidence_id: (row, origin)
                    for row in session.ledger.active_for_case(session.case.case_id)
                    if row.evidence_id in evidence
                    and (origin := observation_rows.get(row.observation_id)) is not None
                    and self.permits_observation(origin)
                }
            basis = self.relation_projection().citation_basis() if topology else {}
            skill_keys = set()
            for item in self.child_skills.historical_slices() if skills else ():
                key = (item.skill_id, item.section_id, item.content_digest)
                doc = self.child_skills.registry.get(item.skill_id)
                if key not in skills or doc is None or doc.metadata.version != item.skill_version:
                    continue
                digest = (doc.metadata.content_digest if item.section_id == "SKILL"
                          else doc.reference_bodies.get(item.section_id, ("", "", ""))[1])
                status, _ = evaluate_applicability(
                    doc.metadata, platforms=self.child_skills.platforms,
                    platform_versions=self.child_skills.platform_versions,
                    protocol_domains=session.scope.protocol_domains,
                )
                if digest == item.content_digest and status not in {
                    "PLATFORM_MISMATCH", "PLATFORM_MATCH_VERSION_MISMATCH", "PROTOCOL_UNSCOPED",
                }:
                    skill_keys.add(key)
            return ({
                ref: row for ref, row in observation_rows.items()
                if row is not None and self.permits_observation(row)
            }, facts, basis, skill_keys)

        def contains(new: object, old: object) -> bool:
            # Additive, still-authorized graph members do not revoke old facts.
            if isinstance(old, dict):
                return isinstance(new, dict) and all(
                    key in new and contains(new[key], value) for key, value in old.items()
                )
            if isinstance(old, (list, tuple)):
                return isinstance(new, (list, tuple)) and all(
                    any(contains(candidate, value) for candidate in new) for value in old
                )
            return new == old

        def bind_source(ref: str) -> bool:
            nonlocal inventory_bound
            if ref == inventory.source_ref:
                inventory_bound = True
            elif (locator := source_locator(ref)) is not None:
                observations.add(locator[0])
                topology_raw_sources.add(ref)
            elif ref.startswith(("span:", "receipt:")):
                topology_raw_sources.add(ref)
            elif ref.startswith(("observation:", "obs:")):
                observation_id = ref.removeprefix("observation:")
                observations.add(observation_id)
                topology_observations.add(observation_id)
            elif ref.startswith("ev:"):
                evidence.add(ref)
            else:
                return False
            return True

        if not all(bind_source(ref) for ref in path_sources):
            raise PermissionDenied("SCOPING_HISTORY_SOURCE_UNAUTHORIZED")
        _, _, basis, _ = current_material()
        selected = {}
        report_only = set()
        for key, disclosed_rows in topology.items():
            row = basis.get(key)
            if row is None:
                raise PermissionDenied("SCOPING_HISTORY_SOURCE_UNAUTHORIZED")
            # Trust the actual Host version at the disclosure boundary. Do not
            # look up today's version when replaying an older assistant turn.
            for disclosed in disclosed_rows:
                if (
                    ("version_ref" in disclosed
                     and disclosed["version_ref"] != f"{key}@{topology_version(row)}")
                    or any(name in disclosed and name in row and not contains(row[name], disclosed[name])
                           for name in (
                               "object", "source_object", "target_object", "reported_target",
                               "binding_refs", "resolves", "attributes", "attribute_sources",
                           ))
                ):
                    raise PermissionDenied("SCOPING_HISTORY_SOURCE_UNAUTHORIZED")
            # Independently bind each known historical source. Only cells
            # supported by those proofs may differ from today's Workbench.
            # If the provenance cannot be checked independently, retain the
            # exact source/value proof in the live check, not merely the ID.
            if row.get("resolution") == "UNRESOLVED":
                report_only.add(key)
                row = original_report_proof(row)
            for binding in row.get("binding_refs", ()):
                if binding not in basis:
                    raise PermissionDenied("SCOPING_HISTORY_SOURCE_UNAUTHORIZED")
            attr_sources = row.get("attribute_sources", {})
            fixed = {}
            versioned = set()
            def bind_support(support: list[dict]) -> bool:
                refs = [
                    ref for source in support
                    for ref in (*source["refs"], *(source.get("validation") or {}).get("locators", ()))
                ]
                bound = [bind_source(ref) for ref in refs]
                return bool(bound) and all(bound)

            for name, support in attr_sources.items():
                if bind_support(support):
                    versioned.add(name)
                else:
                    fixed[name] = support

            attributes = {}
            for name, value in row.get("attributes", {}).items():
                if name in versioned:
                    continue
                attributes[name] = value
            selected[key] = {
                **{name: value for name, value in row.items() if name not in (
                    "attribute_sources", "attributes",
                )},
                **({"attribute_sources": fixed} if fixed else {}),
                **({"attributes": attributes} if "attributes" in row else {}),
            }
        previous_observations, previous_facts, _, _ = current_material()

        def validate() -> None:
            self.check_action_context()
            live_scope = session.delegation_authority()
            if (
                task != session.case.task or epochs != session.epochs
                or policy != session.allow_model_raw_output or scope.targets != live_scope.targets
                or not scope.observation_targets <= live_scope.observation_targets
                or inventory_bound and inventory != session.inventory
            ):
                raise PermissionDenied("SCOPING_HISTORY_AUTHORITY_CHANGED")
            if access is not None:
                access.require_command_disclosures(disclosed_messages)
            live_observations, live_facts, live_basis, live_skills = current_material()
            if (
                not observations <= live_observations.keys()
                or any(live_observations[key] != row for key, row in previous_observations.items())
                or not evidence <= live_facts.keys()
                or any(live_facts[key] != row for key, row in previous_facts.items())
                or any(live_observations[ref].status is not ObservationStatus.SUCCEEDED
                       for ref in topology_observations)
                or any(
                    key not in live_basis or not contains(
                        original_report_proof(live_basis[key]) if key in report_only else live_basis[key],
                        row,
                    ) for key, row in selected.items()
                )
                or not skills <= live_skills
            ):
                raise PermissionDenied("SCOPING_HISTORY_SOURCE_UNAUTHORIZED")
            if topology_raw_sources:
                if access is None:
                    raise PermissionDenied("SCOPING_HISTORY_SOURCE_UNAUTHORIZED")
                resolve = access.topology_sources()
                if any(resolve(ref) is None for ref in topology_raw_sources):
                    raise PermissionDenied("SCOPING_HISTORY_SOURCE_UNAUTHORIZED")
            if raw and not policy:
                raise PermissionDenied("SCOPING_HISTORY_SOURCE_UNAUTHORIZED")
            archives = raw | referenced_archives
            if archives:
                if access is None:
                    raise PermissionDenied("SCOPING_HISTORY_SOURCE_UNAUTHORIZED")
                with access.store.transaction(write=False) as tx:
                    if any(tx.invalidations(session.case.case_id, f"ev:{ref}:raw-cli")
                           for ref, _, _ in archives):
                        raise PermissionDenied("SCOPING_HISTORY_SOURCE_UNAUTHORIZED")
                for ref, stream, digest in archives:
                    row, locator = access._raw_ref(ref, stream)
                    if locator.digest != digest:
                        raise PermissionDenied("SCOPING_HISTORY_SOURCE_UNAUTHORIZED")
                    archive = access.store.raw_outputs(row.case_id)
                    stamp = archive.archive_stamp(digest, locator.captured_bytes)
                    key = (ref, stream, digest)
                    if verified_raw.get(key) != stamp:
                        if locator.captured_bytes:
                            archive.read_capture(digest, locator.captured_bytes, account=lambda _: None)
                        elif digest != sha256(b"").hexdigest():
                            raise PermissionDenied("SCOPING_HISTORY_SOURCE_UNAUTHORIZED")
                        verified_raw[key] = stamp

        validate()
        return validate

    def submit_topology(
        self, update: ScopingTopologyUpdate, delivered: Collection[str],
    ) -> dict[str, JsonValue]:
        selection = self.relation_projection()
        events = self.runner.session.trace.events
        start = len(events)
        self._removal_event = None
        receipt = commit_topology_update(
            self.runner.session, update, access=self.child_access,
            delivered_evidence=delivered,
            visible_refs=selection.citation_basis().keys(),
            devices=frozenset(self.boundary_devices), permits=self.permits_observation,
            delegation_id=self.delegation_id, advance_footprint=self.advance_footprint,
        )
        if isinstance(items := receipt.get("topology_refs"), list):
            self.topology_refs.update(item for item in items if isinstance(item, str))
        if receipt["status"] == "COMMITTED" and receipt["removed_refs"]:
            commits = [
                (index, event) for index, event in enumerate(events[start:], start)
                if event.get("kind") == "scoping_topology_committed"
                and event["payload"].get("delegation_id") == self.delegation_id
                and all(event["payload"].get(key) == value for key, value in receipt.items())
            ]
            if len(commits) == 1:
                index, event = commits[0]
                self._removal_event = index, deepcopy(event), deepcopy(receipt)
        return receipt

    def committed_removal_feedback(
        self, results: tuple[dict, ...],
    ) -> tuple[dict, Callable[[], None]] | None:
        """Project only the still-authorized amendment, never the removed object."""
        if self._removal_event is None:
            return None
        index, event, receipt = self._removal_event
        if sum(result == receipt for result in results) != 1:
            return None
        material = frozenset(
            ref for row in event["payload"]["removals"] for ref in row["material_refs"]
        )
        session = self.runner.session
        store, access = session.store, self.child_access
        if store is None or access is None or not material:
            return None
        case_id = session.case.case_id
        authorize_sources = self.bind_delegated_history(
            {"basis_refs": sorted(material)}, (), lambda *_: None,
        )

        def authorize() -> None:
            authorize_sources()
            with store.transaction(write=False) as tx:
                durable = tx.diagnosis_events(case_id)
                if index >= len(durable) or durable[index] != event:
                    raise PermissionDenied("SCOPING_REMOVAL_ACK_NOT_COMMITTED")
                facts = {
                    row.evidence_id: row for row in tx.evidence(case_id) if row.evidence_id in material
                }
                for row in facts.values():
                    roots = source_observation_ids((row,))
                    if not roots or any(
                        (source := tx.observation(case_id, ref)) is None
                        or source.status is not ObservationStatus.SUCCEEDED
                        or not self.permits_observation(source)
                        or any(source.payload.get(key) != value
                               for key, value in session.epochs.model_dump().items())
                        for ref in roots
                    ):
                        raise PermissionDenied("SCOPING_REMOVAL_ACK_SOURCE_UNAVAILABLE")
            resolve = access.topology_sources()
            for ref in material:
                if ref.startswith(("receipt:", "span:")):
                    allowed = resolve(ref) is not None
                elif (row := facts.get(ref)) is not None:
                    digest = row.fact.get("archive_digest")
                    allowed = (
                        (row.fact.get("stdout_digest") is None or resolve(ref) == row.observation_id)
                        and (digest is None or isinstance(digest, str) and access.projection_is_current(row)
                             and access.permits_topology_window(row.observation_id, digest))
                    )
                else:
                    allowed = False
                if not allowed:
                    raise PermissionDenied("SCOPING_REMOVAL_ACK_SOURCE_UNAVAILABLE")

        try:
            authorize()
        except DomainError:
            return None
        return {"status": "COMMITTED", "removed_refs": list(receipt["removed_refs"])}, authorize

    def prepare_assertions(
        self, delivered: Collection[str], invocation: str, tool_call_id: str,
    ) -> Callable[[StructuralAssertion, int], dict[str, JsonValue]]:
        from anthill.case.orchestration.structural_assertions import commit_structural_assertion

        selection = self.relation_projection()
        visible = frozenset(selection.citation_basis())
        devices = frozenset(self.boundary_devices)
        material_cache: dict = {}
        session = self.runner.session

        def apply(item: StructuralAssertion, index: int) -> dict[str, JsonValue]:
            receipt = commit_structural_assertion(
                session, item, access=self.child_access, delivered_evidence=delivered,
                visible_refs=visible, devices=devices, permits=self.permits_observation,
                delegation_id=self.delegation_id, invocation=invocation,
                tool_call_id=tool_call_id, item_index=index,
                advance_footprint=self.advance_footprint, material_cache=material_cache,
            )
            if isinstance(items := receipt.get("topology_refs"), list):
                if receipt["status"] == "COMMITTED":
                    changed = receipt.get("changed_refs")
                    self.topology_refs.update(
                        ref for ref in (changed if isinstance(changed, list) else items) if isinstance(ref, str)
                    )
                # The wire returns a bounded subject/endpoint set, not the delta.
                refs = [ref for ref in items if isinstance(ref, str) and ref.startswith("topology:")]
            else:
                refs = []
            status = receipt["status"]
            if status not in ("COMMITTED", "NO_CHANGE"):
                return {"outcome": status, **{
                    name: receipt[name] for name in ("code", "field_path", "detail") if name in receipt
                }}
            outcome = "WRITTEN" if status == "COMMITTED" else "ALREADY_EXISTS"
            result: dict[str, JsonValue] = {"outcome": outcome}
            if refs:
                result["refs"] = refs[:3]
            if outcome == "WRITTEN":
                result["changes"] = receipt["changes"]
            if assurance := receipt.get("assurance"):
                result["assurance"] = assurance
            if indices := receipt.get("basis_indices"):
                result["basis_indices"] = indices
            return result

        return apply

    def material_identity(self, ref: str) -> object:
        session = self.runner.session
        if (fact := session.ledger.get(ref)) is not None:
            return (
                self.material_identity(fact.observation_id), fact.subject_key,
                dumps(fact.fact, sort_keys=True),
            )
        if ref.startswith("receipt:") and self.child_access:
            if (receipt := self.child_access.confirmed_stdout_receipt(ref)) is not None:
                return (
                    self.material_identity(receipt.observation_id), receipt.stream,
                    receipt.blob_digest, receipt.start, receipt.end,
                )
        row = next((row for row in session.committed_observations if row.observation_id == ref), None)
        if row is None or row.request is None:
            return ref
        return diagnosis_read_key(row.request, session.epochs)

    def semantic_state(self) -> tuple:
        session = self.runner.session
        return (
            {key: semantic_attributes(row) for key, row in session.network_context.nodes.items()},
            {key: semantic_attributes(row) for key, row in session.network_context.edges.items()},
        )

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

    def delivered_material_observation(self) -> str | None:
        """Find current, useful material actually received by this Scoping invocation."""
        session = self.runner.session
        epochs = session.epochs.model_dump()
        current = {
            row.observation_id for row in session.committed_observations
            if row.case_id == session.case.case_id and row.status is ObservationStatus.SUCCEEDED
            and row.error_code is None and self.permits_observation(row)
            and all(value is not None and row.payload.get(key) == value
                    for key, value in epochs.items())
        }
        access = self.child_access
        verify_archive = access.topology_sources() if access is not None else None
        for record in session.ledger.active_for_case(session.case.case_id):
            if (
                record.evidence_id not in self.delivered_evidence
                or record.observation_id not in current
                or not record.fact or record.fact.get("kind") == "raw_cli"
                or _epoch_match(record.version, session.epochs) is not EpochMatch.MATCH
            ):
                continue
            if record.fact.get("stdout_digest") is not None and (
                verify_archive is None
                or verify_archive(record.evidence_id) != record.observation_id
            ):
                continue
            if (digest := record.fact.get("archive_digest")) is not None and (
                access is None or not isinstance(digest, str)
                or not access.projection_is_current(record)
                or not access.permits_topology_window(record.observation_id, digest)
            ):
                continue
            return record.observation_id
        if access is not None and verify_archive is not None:
            # Inspecting a Span delivers a stdout window through the same per-role Receipt path.
            for identity in reversed(access.receipts):
                if (
                    (receipt := access.confirmed_stdout_receipt(identity)) is not None
                    and receipt.observation_id in current
                    and verify_archive(f"receipt:{identity}") == receipt.observation_id
                ):
                    return receipt.observation_id
        return None

    def permits_observation(self, row: ObservationRecord) -> bool:
        if row.device.upper() not in self.boundary_devices or not self.runner.session.permits_relation_source(row):
            return False
        if row.request is None or not self.permits_scope_request(row.request):
            return False
        if self.parent is None:
            return True
        assert self.permits_parent_observation is not None
        return self.permits_parent_observation(row)

    def query_path(self, requested: PathQuery) -> PathResult:
        return reconstruct_path(
            requested, self.relation_projection(), self.runner.projector.current_path_evidence,
            deadline=monotonic() + max(0, self.seconds()),
        ).model_copy(update={"case_revision": self.runner.session.case.revision})

    def relation_projection(self) -> TopologySelection:
        return self.runner.projector.structural_projection(
            permitted=self.permits_observation, role_access=self.child_access,
            devices=frozenset(self.boundary_devices),
        )

    def seconds(self) -> float:
        session = self.runner.session
        seconds = session.read_seconds()
        if self.deadline is not None:
            seconds = min(seconds, self.deadline - monotonic())
        if self.parent is not None:
            assignment, host = self.parent
            seconds = min(seconds, host.remaining_seconds(assignment))
        return seconds

    def scoping_availability(self, resource: BudgetResource) -> int | float:
        case = self.runner.session.budget
        case_available = case.available(resource)
        used = case.used.get(resource, 0) - self.initial_budget.get(resource, 0)
        parent_available = None
        if self.parent:
            assignment, host = self.parent
            parent_used = host.resource_usage(assignment).get(resource.value, 0)
            used = parent_used - self.initial_parent_usage.get(resource.value, 0)
            case_available += case.reservations.get(assignment.budget.lease_ref, {}).get(resource, 0)
            case_available -= parent_used
            parent_available = self.parent_budget(resource) - self.parent_reserve.get(resource, 0)
        available = case_available - self.case_reserve.get(resource, 0)
        if parent_available is not None:
            available = min(available, parent_available)
        if resource is BudgetResource.LLM_CALL:
            backend = self.runner.model_calls_remaining()
            if backend is not None:
                available = min(available, backend)
        local = {
            BudgetResource.NETWORK_READ: self.limits.max_reads,
            BudgetResource.LLM_CALL: self.limits.max_calls,
            BudgetResource.EVIDENCE_ACCESS: self.limits.max_accesses,
            BudgetResource.MODEL_RAW_BYTES: self.limits.max_raw_bytes,
        }.get(resource)
        return max(0, min(available, local - used) if local is not None else available)

    def initial_block(self) -> str | None:
        session = self.runner.session
        if self.seconds() <= 0:
            return "SCOPING_DEADLINE"
        if session.archive_failed:
            return "RAW_OUTPUT_ARCHIVE_FAILED"
        if not self.scoping_availability(BudgetResource.LLM_CALL):
            return "SCOPING_MODEL_BUDGET"
        if not getattr(self.runner.model, "supports_native_tools", True):
            return "MODEL_TOOLS_UNSUPPORTED"
        if not self.initial:
            return None
        if self.scoping_availability(BudgetResource.NETWORK_READ) and any(self.read_operations().values()):
            return None
        pack = self.child_pack()
        if pack.topology.nodes or pack.topology.edges or any(
            row.active and row.epoch_match is EpochMatch.MATCH and row.fact.get("kind") != "raw_cli"
            for row in pack.evidence_summary
        ) or (
            self.child_access is not None
            and self.scoping_availability(BudgetResource.EVIDENCE_ACCESS)
            and self.child_access.raw_turn_capacity()
            and any(self.child_access.archived_stdout_hint(row.observation_id)
                    for row in pack.observation_summary)
        ):
            return None
        return "NO_SAFE_READ_SCOPE"

    def advance_footprint(self, rows: Collection[ObservationRecord]) -> InvestigationScope:
        session = self.runner.session
        scope = session.scope
        if not self.initial:
            return scope
        devices = {
            row.device for row in rows
            if self.permits_observation(row) and row.status is ObservationStatus.SUCCEEDED
            and not row.truncated and row.raw_archive_status != "FAILED"
            and row.normalization_status != "FAILED"
            and row.payload.get("config_epoch") == session.epochs.config_epoch
            and row.payload.get("state_epoch") == session.epochs.state_epoch
            and (row.operation != READ_CLI or _complete_stdout_digest(row) is not None)
        } - scope.observation_targets
        if not devices:
            return scope
        return InvestigationScope.model_validate(scope.model_dump() | {
            "revision": scope.revision + 1,
            "observation_targets": scope.observation_targets | devices,
            "frontier_targets": scope.frontier_targets - devices,
            "readiness": ScopeReadiness.READY,
            "readiness_detail": "",
        })

    def permits_catalog_request(self, request: ReadRequest) -> bool:
        if not self.permits_scope_request(request):
            return False
        if self.parent is not None:
            assignment, host = self.parent
            return host.permits_observation(assignment, request)
        return True

    def permits_scope_request(self, request: ReadRequest) -> bool:
        if self.parent is not None:
            return True  # The parent Host independently checks its scope and read authority.
        scope = self.runner.session.delegation_authority()
        if not scope.targets:
            return request.device in self.boundary_devices
        target = observation_target(request)
        return target is not None and scope.admits(target)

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

    def model_input(self, context: ContextPack) -> dict:
        view = self.runner.projector.scoping_model_input(context)
        from anthill.case.references import present_topology_versions

        present_topology_versions(view.get("topology", {}), self.relation_projection().citation_basis())
        selectors = []
        if self.parent is not None:
            assignment, host = self.parent
            selectors = host.executable_read_targets(
                assignment, cli_candidates=self.runner.probe_gw.cli_command_examples,
                admit_cli=self.runner.probe_gw.admit_cli_request,
                require_network_view=self.runner.session.require_available_network_view,
            )
            selectors = {
                operation: [row for row in rows if row["device"] in self.boundary_devices]
                for operation, rows in selectors.items()
            }
            selectors = {operation: rows for operation, rows in selectors.items() if rows}
        elif self.runner.session.scope.targets:
            selectors = [
                target.model_dump(mode="json", exclude_defaults=True)
                for target in self.runner.session.scope.targets
                if target.device in self.boundary_devices
            ]
        if selectors:
            view.setdefault("authorized_investigation", {})["exact_read_selectors"] = selectors
        return view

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
        acquired = self.topology_refs | {
            ref for ref, fingerprint in session.network_context.fingerprints().items()
            if self.initial_topology.get(ref) != fingerprint
        }
        return self.runner.projector.pack(
            self.goal,
            relation_refs=tuple(sorted(self.queried_topology if self.initial else acquired)),
            acquired_topology=acquired if self.initial else (),
            evidence_refs=tuple(
                row.evidence_id
                for row in session.ledger.active_for_case(session.case.case_id)
                if row.observation_id in observed
            ),
            skills=self.child_skills,
            role_access=self.child_access,
            take_skill_feedback=take_skill_feedback,
            scope=session.scope,
            scoped_devices=frozenset(self.boundary_devices),
            permitted=self.permits_observation,
            scoped_read_operations=self.read_operations(),
        )

    async def child_read(
        self,
        read: DiagnosisReadProposal | CliReadProposal,
        allow_new_read: bool,
    ) -> tuple[bool, JsonValue | None] | tuple[bool, None, str, dict[str, JsonValue], bool]:
        session = self.runner.session
        context = self.child_pack()
        evidence_refs = read.evidence_refs if isinstance(read, DiagnosisReadProposal) else ()
        try:
            operation = read.operation if isinstance(read, DiagnosisReadProposal) else READ_CLI
            if operation not in self.read_operations().get(read.device.upper(), ()):
                raise PermissionDenied("DISCOVER_OPERATION_NOT_AUTHORIZED")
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
                    available_reads=self.parent_budget(BudgetResource.NETWORK_READ) if self.parent else None,
                )
            if not self.permits_scope_request(admitted.request):
                raise PermissionDenied("DISCOVER_READ_OUTSIDE_ACTIVE_SCOPE")
            if self.parent is not None:
                assignment, host = self.parent
                host.authorize_turn(assignment)
                if not host.permits_observation(assignment, admitted.request):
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
                "resource": BudgetResource.NETWORK_READ.value,
                "available": 0,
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
        before = session.network_context
        previously_known = self.runner.progress.trusted_context(
            permitted=self.permits_observation, relations=self.relation_projection(),
        )
        fresh_raw = await self.runner.read_coordinator.commit_read(
            admitted, SCOPING_ROLE, self.seconds(),
            assignment=self.parent[0] if self.parent else None,
            host=self.parent[1] if self.parent else None,
            advance_footprint=self.advance_footprint,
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
        after = self.relation_projection()
        updates: dict[str, JsonValue] = {}
        if admitted.reused_from is None:
            for label, previous, current, visible in (
                ("nodes", before.nodes, session.network_context.nodes, (row.id for row in after.nodes)),
                ("edges", before.edges, session.network_context.edges,
                 (row.summary.id for row in after.edges)),
            ):
                changed = [ref for ref in visible if current.get(ref) != previous.get(ref)]
                if changed:
                    updates[label] = {"count": len(changed), "refs": changed[:12]}
        return (
            fresh_raw
            or bool(self.runner.progress.trusted_context(
                permitted=self.permits_observation, relations=after,
            ) - previously_known),
            None,
            observation.observation_id,
            updates,
            admitted.reused_from is not None,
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
        if status == "CATALOG_SEARCHED":
            return False, None
        return False, status
