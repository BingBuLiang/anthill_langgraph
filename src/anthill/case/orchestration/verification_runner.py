"""Authorize verification work and bind each assignment’s host callbacks."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from dataclasses import field as dataclass_field
from datetime import datetime, timedelta
from functools import partial
from hashlib import sha256
from ipaddress import ip_address
from json import dumps, loads
from time import monotonic
from typing import Literal
from uuid import uuid4

from pydantic import TypeAdapter, ValidationError

from anthill.case.assembly import AssembleDelegation, Assembly
from anthill.case.context_pack import build_context_pack
from anthill.case.epistemic_history import EpistemicCommit, KnowledgeProjection
from anthill.case.evidence_access import ACCESS_LIMITS
from anthill.case.orchestration.assessment_projection import (
    AssessmentContext,
)
from anthill.case.orchestration.context_projector import DiagnosisContextProjector
from anthill.case.orchestration.diagnosis_read import (
    admit_cli_read,
    admit_diagnosis_read,
    diagnosis_read_key,
    diagnosis_read_request,
)
from anthill.case.orchestration.progress import ProgressAndStallTracker
from anthill.case.orchestration.read_coordinator import (
    DiagnosisReadCoordinator,
)
from anthill.case.orchestration.scoping_runner import ScopingRunner
from anthill.case.orchestration.session import DiagnosisSession, _has_completed_verification_handoff
from anthill.case.orchestration.verification_admission import stable_claim_id
from anthill.case.orchestration.verification_host import (
    CAPABILITY_GAP_CODES,
    VerificationHost,
)
from anthill.case.orchestration.verification_material import capture_is_exact
from anthill.case.orchestration.verification_update import Grounding, stage_verification_update
from anthill.case.orchestration.cognition import (
    cognition_view, commit_cognition, evidence_pin, note_claim_delivery, topology_ref, topology_version,
)
from anthill.contracts.cognition import Producer, SubmitClaims
from anthill.case.references import ReferenceIssue, resolve_evidence
from anthill.case.sqlite_store import DomainTransaction
from anthill.contracts.addressing import RoutePrefix
from anthill.contracts.case import CaseRecord
from anthill.contracts.claims import AtomicClaim
from anthill.contracts.context_pack import (
    ContextEpochs,
    ContextPack,
    ContextPackFocus,
    CriticalUnknownStateSummary,
    EpochMatch,
    HypothesisStateSummary,
    QuestionInvestigationResult,
    ReadFeedback,
)
from anthill.contracts.enums import (
    AssertionPolarity,
    BudgetResource,
    CaseStatus,
    CoverageCompleteness,
    EvidenceOrigin,
    ObservationStatus,
    TruthValue,
)
from anthill.contracts.errors import (
    BudgetExceeded,
    ContractViolation,
    PermissionDenied,
    UnsupportedCapability,
)
from anthill.contracts.evidence import EvidenceRecord
from anthill.contracts.evidence_access import (
    EvidenceAction,
    EvidenceQuote,
    InspectMaterialAction,
    ReadEvidenceAction,
    SearchEvidenceAction,
    SelectStructureAction,
)
from anthill.contracts.findings import VerificationFinding
from anthill.contracts.goals import (
    AssessmentPremise,
    AssessmentRecord,
    CliCaptureAccess,
    GoalAnalysis,
    GoalResolutionStatus,
    InspectEvidenceAction,
    LoadSkillAction,
    ReadCliAction,
    ReadNetworkAction,
    RequestVerificationRead,
    SubmitVerificationUpdate,
    VerificationCognitionRecord,
    VerificationGoal,
    VerificationGoalProposal,
    VerificationReferenceIssue,
    VerificationReport,
)
from anthill.contracts.network import READ_CLI, ReadRequest, ReadScope
from anthill.contracts.observations import ObservationRecord, OutputStream
from anthill.contracts.paths import PathGoal, PathResult
from anthill.contracts.scopes import InvestigationScope, InvestigationTarget
from anthill.diagnosis.agents.structured import StructuredModel
from anthill.diagnosis.general_diagnosis.supervisor import (
    DiagnosisTurn,
)
from anthill.diagnosis.hypothesis_verification import HypothesisVerificationAgent
from anthill.diagnosis.hypothesis_verification.planner import ModelVerificationPlanner
from anthill.diagnosis.hypothesis_verification.tool import (
    VerificationWork,
)
from anthill.evidence.coverage import observed_absence_domain
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.evidence.observations import InMemoryObservationStore
from anthill.knowledge.skills import SkillSessionState
from anthill.network.capabilities import (
    READ_BGP_PEER,
    READ_BGP_ROUTE,
    READ_DEVICE_CONFIG,
    READ_IP_ROUTE,
)
from anthill.network.gateway import GatekeepingReadGateway
from anthill.network.path_reconstruction import reconstruct_path
from anthill.network.raw_outputs import MAX_WINDOW_BYTES
from anthill.network.topology_query import TopologySelection
from anthill.network.route_projection import ROUTE_PROJECTION_KINDS
from anthill.verification.predicates import build_first_registry

_ROUTE_PREFIX = TypeAdapter(RoutePrefix)
_BGP_VERIFICATION_SELECTORS = {
    READ_BGP_ROUTE: ("vrf", "afi_safi", "table", "prefix"),
    READ_IP_ROUTE: ("vrf", "afi_safi", "table", "prefix"),
    READ_BGP_PEER: ("vrf", "afi_safi", "peer"),
}
VERIFICATION_OPERATIONS = frozenset(
    operation
    for spec in build_first_registry().specifications
    for operation in spec.acquisition_operations
)


def _goal_reference_issue(
    goal: VerificationGoal,
    turn: DiagnosisTurn,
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
            "evaluation_context_ref",
            (goal.evaluation_context_ref,),
            {f"eval:{context.case_id}"},
            "evaluation_context_ref in the runtime input",
        ),
        (
            "hypothesis_refs",
            goal.hypothesis_refs,
            {item.ref for item in turn.hypotheses}
            | {item.ref for item in context.epistemic_state.hypotheses},
            "new or committed hypotheses",
        ),
        (
            "critical_unknown_refs",
            goal.critical_unknown_refs,
            {item.ref for item in turn.critical_unknowns}
            | {item.ref for item in context.epistemic_state.critical_unknowns},
            "new or committed critical unknowns",
        ),
        (
            "finding_refs",
            goal.finding_refs,
            {item.finding.finding_id for item in context.finding_summary},
            "current context_pack.finding_summary",
        ),
        (
            "evidence_refs",
            goal.evidence_refs,
            active_evidence.keys(),
            "current assignment context or applicable Evidence delivered to GDA",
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


def _route_input_issue(
    call: VerificationGoalProposal,
    case: CaseRecord,
    scope: InvestigationScope,
    ledger: InMemoryEvidenceLedger,
    epochs: ContextEpochs,
) -> VerificationReferenceIssue | None:
    ref = call.route_input_evidence_ref
    if ref is None:
        return None

    def rejected(code: str, source: str) -> VerificationReferenceIssue:
        return VerificationReferenceIssue(
            field="goal.route_input_evidence_ref",
            code=code,
            invalid_refs=(ref,),
            reference_source=source,
        )

    record = next(
        (item for item in ledger.active_for_case(case.case_id) if item.evidence_id == ref), None
    )

    # 输入证据的“读哪个视图”由策略阶段决定（Pilot-B 起逐 Peer 视图可验证）：
    # - `bgp_import` 的输入是“从某个 Peer 收到、还没过入向策略”的实际 NLRI，
    #   必须来自 `adj_rib_in_pre_policy`（8 段域，Peer 在 index 5）；
    # - `bgp_export` 的输入是“本机已选定的在 Loc-RIB 里的路由”（7 段域）。
    # 一个验证调用里所有策略目标阶段必须一致，混合方向的目标拒绝。
    targets = tuple(target for target in call.targets if target.prefix is not None)
    if not targets:
        return rejected(
            "ROUTE_INPUT_TARGET_MISMATCH",
            "Provide a policy target with a concrete NLRI prefix for the observed route.",
        )
    stages = {target.stage for target in targets}
    if stages - {"bgp_import", "bgp_export"}:
        return rejected(
            "ROUTE_INPUT_TARGET_MISMATCH",
            "Policy route input is only defined for bgp_import / bgp_export targets.",
        )
    if len(stages) != 1:
        return rejected(
            "ROUTE_INPUT_TARGET_MISMATCH",
            "Route input evidence cannot bind both an import and an export policy stage.",
        )
    stage = next(iter(stages))
    if stage == "bgp_import":
        expected_table = "adj_rib_in_pre_policy"
        expected_len = 8
        semantics_index = 7
    else:
        expected_table = "loc_rib"
        expected_len = 7
        semantics_index = 6

    if (
        call.requested_operation != READ_DEVICE_CONFIG
        or record is None
        or record.capability != READ_BGP_ROUTE
        or record.origin is not EvidenceOrigin.OBSERVED_STATE
        or record.coverage.completeness is not CoverageCompleteness.COMPLETE
        or record.fact.get("present") is not True
        or epochs.config_epoch is None
        or epochs.config_epoch != record.version.config_epoch
        or epochs.state_epoch is None
        or epochs.state_epoch != record.version.state_epoch
    ):
        return rejected(
            "ROUTE_INPUT_EVIDENCE_UNAVAILABLE",
            "Use active same-epoch selected-route evidence with a complete observation.",
        )

    try:
        domain = loads(record.coverage.domain)
    except ValueError:
        domain = None
    if not (
        isinstance(domain, list)
        and len(domain) == expected_len
        and domain[0] == "BGP_ROUTE"
        and all(isinstance(value, str) for value in domain)
        and domain[4] == expected_table
        and domain[semantics_index] in {"exact_prefix", "covering_prefixes", "longest_prefix_match"}
        and record.subject_key == record.coverage.domain
        and case.task.can_read(domain[1])
        and scope.observes(domain[1])
    ):
        return rejected(
            "ROUTE_INPUT_SCOPE_MISMATCH",
            f"Use an authorized {expected_table} evidence scope for the {stage} policy stage.",
        )
    prefixes = record.fact.get("observed_prefixes")
    if not isinstance(prefixes, list) or len(prefixes) != 1 or not isinstance(prefixes[0], str):
        return rejected(
            "ROUTE_INPUT_UNRESOLVED",
            "Select evidence for one actual NLRI. If multiple routes cover the address, "
            "observe the relevant route separately before evaluating its policy.",
        )
    if any(
        (target.device, target.vrf, target.afi_safi, target.prefix)
        != (domain[1], domain[2], domain[3], prefixes[0])
        or target.stage != stage
        for target in targets
    ):
        return rejected(
            "ROUTE_INPUT_TARGET_MISMATCH",
            "Use the observed NLRI verbatim as the policy target prefix, in the same VRF and AFI.",
        )
    if stage == "bgp_import":
        # 8 段域里 Peer 在 index 5：被评估的入向策略必须绑定到“观察到收到的那个 Peer”，
        # 不能把 A 收到的路由硬套在 B 的入向策略上。
        peer = domain[5]
        if any(target.peer is None or target.peer != peer for target in targets):
            return rejected(
                "ROUTE_INPUT_TARGET_MISMATCH",
                "Use the observed peer verbatim as the policy input peer for the import stage.",
            )
    return None


def _bind_delivered_route_input(
    call: VerificationGoalProposal,
    candidate_refs: tuple[str, ...],
    delivered_refs: set[str],
    case: CaseRecord,
    scope: InvestigationScope,
    ledger: InMemoryEvidenceLedger,
    epochs: ContextEpochs,
) -> VerificationGoalProposal:
    """Bind only a uniquely applicable route already delivered to the proposer."""
    if (
        call.requested_operation != READ_DEVICE_CONFIG
        or not call.targets
        or any(
            target.prefix is None or target.stage not in {"bgp_import", "bgp_export"}
            for target in call.targets
        )
        or call.route_input_evidence_ref is not None
    ):
        return call
    matches = []
    for ref in dict.fromkeys(candidate_refs):
        if ref not in delivered_refs:
            continue
        candidate = call.model_copy(update={"route_input_evidence_ref": ref})
        if _route_input_issue(candidate, case, scope, ledger, epochs) is None:
            matches.append(ref)
    if len(matches) != 1:
        return call
    return call.model_copy(update={"route_input_evidence_ref": matches[0]})


def _goal_key(
    call: VerificationGoalProposal, context: ContextPack, goal: VerificationGoal,
    cli_capture_commands: Mapping[str, Mapping[str, CliCaptureAccess]],
) -> tuple[object, ...]:
    return (
        context.investigation_scope.revision,
        context.task_constraints.revision,
        context.target_epochs.config_epoch,
        context.target_epochs.state_epoch,
        call.requested_operation,
        goal.route_input_evidence_ref,
        tuple(
            sorted(dumps(target.model_dump(mode="json"), sort_keys=True) for target in call.targets)
        ),
        goal.purpose,
        tuple(sorted(goal.hypothesis_refs)),
        tuple(sorted(
            (row.ref, row.last_revision) for row in context.epistemic_state.critical_unknowns
            if row.ref in goal.critical_unknown_refs
        )),
        tuple(sorted(goal.object_refs)),
        tuple(sorted(goal.finding_refs)),
        tuple(sorted(call.evidence_refs)),
        call.evidence_handoff_requested,
        tuple(sorted((read.device, read.command) for read in call.cli_reads)),
        tuple(sorted(goal.span_refs)),
        goal.parent_goal_ref,
        goal.assessment_scope,
        goal.causal_scope,
        goal.verification_scope,
        goal.mechanism_subject,
        goal.mechanism_revision,
        goal.mechanism_statement,
        # A peer selector alone does not express which property the verifier should check.
        goal.question,
        tuple((device, tuple(sorted(commands.items())))
              for device, commands in sorted(cli_capture_commands.items())),
    )


@dataclass
class VerificationRunner:
    session: DiagnosisSession
    progress: ProgressAndStallTracker
    read_coordinator: DiagnosisReadCoordinator
    model: StructuredModel
    assemble: AssembleDelegation[VerificationHost]
    probe_gw: GatekeepingReadGateway
    max_rounds: int
    installed_operations: frozenset[str]
    operations: frozenset[str]
    projector: DiagnosisContextProjector
    scoping_runner: ScopingRunner | None = None
    answered_goals: dict[tuple[object, ...], tuple[VerificationReport, frozenset[str]]] = (
        dataclass_field(
            default_factory=dict,
            init=False,
        )
    )
    completed_open_goals: dict[
        tuple[object, ...],
        tuple[
            VerificationReport,
            frozenset[str],
            tuple[str, ...],
            dict[BudgetResource, int],
        ],
    ] = dataclass_field(default_factory=dict, init=False)
    def cli_capture_grants(
        self, call: VerificationGoalProposal,
    ) -> dict[str, dict[str, CliCaptureAccess]]:
        """Bind whole captures to exact commands within an explicitly device-wide parent."""
        session = self.session
        targets = {target.device.upper() for target in call.targets}

        def authorized(device: str, command: str) -> str:
            device = device.upper()
            target = InvestigationTarget(device=device)
            if device not in targets or not session.scope.admits(target):
                raise PermissionDenied("CLI_CAPTURE_OUTSIDE_PARENT_SCOPE")
            request = ReadRequest(
                case_id=session.case.case_id, request_id="verification-cli-grant",
                operation=READ_CLI, device=device, args={"command": command},
            )
            normalized, _ = self.probe_gw.admit_cli_request(request)
            return normalized.args["command"]

        grants: dict[str, dict[str, CliCaptureAccess]] = {}
        for item in call.cli_reads:
            command = authorized(item.device, item.command)
            grants.setdefault(item.device.upper(), {})[command] = "ACQUIRE_AND_ARCHIVE"
        origins = {
            row.observation_id
            for ref in set(call.evidence_refs) & session.delivered_question_basis
            if (row := session.ledger.get(ref)) is not None
            and not session.ledger.invalidations(ref)
        }
        for row in session.committed_observations:
            request = row.request
            if (
                row.observation_id not in origins or row.status is not ObservationStatus.SUCCEEDED
                or request is None or request.operation != READ_CLI or request.scope != ReadScope()
                or not row.matches_request(request)
                or not isinstance(command := request.args.get("command"), str)
            ):
                continue
            try:
                normalized = authorized(row.device, command)
            except (ContractViolation, PermissionDenied, UnsupportedCapability):
                continue
            if normalized == command:
                grants.setdefault(row.device.upper(), {}).setdefault(command, "ARCHIVE")
        return grants

    def authorize(
        self, turn: DiagnosisTurn, goal: VerificationGoal, call: VerificationGoalProposal,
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
                status=GoalResolutionStatus.BLOCKED,
                execution_outcome="BLOCKED",
                answer=stop,
                goal_question=goal.question,
                stop_reason=stop,
                rounds=0,
                decision_impact=goal.expected_decision_impact,
                reason_codes=(stop,),
                unresolved_conditions=(reason,),
                unresolved_unknown_refs=goal.critical_unknown_refs,
                reference_issues=(issue,) if issue else (),
            )
            session.trace.record("verification_report", report)
            self.progress.record_progress(
                capability_gaps=(
                    (call.requested_operation,)
                    if stop == "UNSUPPORTED" and call.requested_operation is not None
                    else ()
                ),
                outcome=stop,
            )
            return report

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
            sent = self.projector.model_context
            original = next((row for row in sent.epistemic_state.hypotheses
                             if row.ref == subject.ref), None) if sent is not None else None
            if original and (original.last_revision, original.mechanism) != (
                subject.last_revision, subject.mechanism,
            ):
                code = "STALE_VERIFICATION_HYPOTHESIS"
                return blocked(code, "The selected mechanism changed after dispatch.",
                               VerificationReferenceIssue(
                                   field="goal.hypothesis", code=code, invalid_refs=(subject.ref,),
                                   reference_source=(
                                       "Select the current mechanism in the refreshed hypothesis "
                                       "list."
                                   ),
                               ))
            goal = goal.model_copy(update={
                "mechanism_subject": subject.ref,
                "mechanism_revision": subject.last_revision,
                "mechanism_statement": subject.mechanism,
            })
            call = call.model_copy(update={"question": goal.proposition})

        issue = _goal_reference_issue(
            goal, turn, context, session.goal_ids,
            session.current_general_evidence(strict_epochs=True),
        )
        if issue is not None:
            return blocked("INVALID_REFERENCE", f"Invalid reference in {issue.field}", issue)
        addressed = tuple(
            item
            for item in context.epistemic_state.critical_unknowns
            if item.ref in goal.critical_unknown_refs
        )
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
            if (
                goal.route_input_evidence_ref is not None
                and goal.route_input_evidence_ref not in session.delivered_question_basis
            ):
                return blocked(
                    "INVALID_REFERENCE",
                    "Use an actually delivered route input.",
                    VerificationReferenceIssue(
                        field="goal.route_input_evidence_ref",
                        code="ROUTE_INPUT_EVIDENCE_NOT_DELIVERED",
                        invalid_refs=(goal.route_input_evidence_ref,),
                        reference_source="delivered route evidence or a current route Finding",
                    ),
                )
            route_issue = _route_input_issue(
                call, session.case, session.scope, session.ledger, session.epochs
            )
            if route_issue is not None:
                return blocked("INVALID_REFERENCE", route_issue.reference_source, route_issue)
            if call.requested_operation is not None:
                if call.requested_operation not in self.installed_operations:
                    raise UnsupportedCapability(
                        f"No end-to-end checker and read path for {call.requested_operation}"
                    )
                if call.requested_operation not in self.operations:
                    raise PermissionDenied(f"READ_NOT_AUTHORIZED: {call.requested_operation}")
            for target in call.targets:
                if not session.case.task.can_read(target.device):
                    raise PermissionDenied(f"READ_NOT_AUTHORIZED: {target.device}")
                if session.scope.ready and not session.scope.admits(target):
                    raise ContractViolation(
                        f"OUTSIDE_INVESTIGATION_SCOPE: {target.device}; use revise_scope "
                        "with a task-related rationale and the current scope revision"
                    )
                if call.requested_operation is not None:
                    required = _BGP_VERIFICATION_SELECTORS.get(call.requested_operation, ())
                    if missing := [field for field in required if not getattr(target, field)]:
                        raise ContractViolation(
                            f"INCOMPLETE_VERIFICATION_TARGET: {target.device} needs "
                            f"{', '.join(missing)} for {call.requested_operation}"
                        )
                    if call.requested_operation in (READ_BGP_ROUTE, READ_IP_ROUTE):
                        try:
                            _ROUTE_PREFIX.validate_python(target.prefix)
                        except ValidationError as exc:
                            raise ContractViolation(
                                f"INVALID_VERIFICATION_TARGET: {target.device} prefix "
                                f"{target.prefix!r} must be a CIDR with zero host bits. "
                                "For a destination address use /32 (IPv4) or /128 (IPv6); "
                                "for an exact route use the canonical network prefix."
                            ) from exc
                if target.peer is not None:
                    try:
                        ip_address(target.peer)
                    except ValueError as exc:
                        raise ContractViolation(
                            "UNKNOWN_PEER_IP: use a concrete peer IP from approved context"
                        ) from exc
            cli_capture_commands = self.cli_capture_grants(call)
            key = _goal_key(call, context, goal, cli_capture_commands)
            if (
                call.requested_operation is None
                and (previous_open := self.completed_open_goals.get(key)) is not None
            ):
                previous_report, evidence_ids, observation_ids, resource_remaining = previous_open
                prior_host, prior_assignment = session.completed_assessments[
                    previous_report.goal_id
                ]
                bound = dict(session.hypothesis_bindings[prior_assignment.assignment_ref])
                current_bindings = {
                    row.ref: row.last_revision
                    for row in context.epistemic_state.hypotheses
                    if row.ref in goal.hypothesis_refs
                }
                if (
                    bound == current_bindings
                    and evidence_ids == session.active_evidence_ids()
                    and observation_ids
                    == tuple(row.observation_id for row in session.committed_observations)
                    and all(
                        session.budget.available(resource) <= amount
                        for resource, amount in resource_remaining.items()
                    )
                    and prior_host.assessment_projection(prior_assignment)
                    == previous_report.agent_assessment
                ):
                    # Return feedback at its admitted identity. No new goal or
                    # assignment is registered and nothing is promoted to an answer.
                    session.trace.append(
                        "verification_assessment_feedback_reused",
                        {
                            "requested_goal_id": goal.goal_id,
                            "source_goal_id": previous_report.goal_id,
                            "assignment_ref": previous_report.assignment_ref,
                        },
                    )
                    self.progress.record_progress(outcome="REUSED_ASSESSMENT_FEEDBACK")
                    return previous_report.model_copy(
                        deep=True, update={"reused_goal_ref": previous_report.goal_id},
                    )
            if previous := self.answered_goals.get(key):
                report, evidence_ids = previous
                visible = {item.finding.finding_id for item in context.finding_summary}
                if evidence_ids == session.active_evidence_ids() and visible.issuperset(
                    report.finding_refs
                ):
                    reused = report.model_copy(
                        update={
                            "goal_id": goal.goal_id,
                            "obligations": (),
                            "reused_goal_ref": report.goal_id,
                            "stop_reason": "REUSED_RESULT",
                            "reason_codes": ("REUSED_RESULT",),
                            "rounds": 0,
                            "observation_refs": (),
                            "span_refs": (),
                            "accepted_assessments": (),
                            "current_assessment_refs": (),
                            "rejected_assessments": (),
                            "agent_assessment": None,
                            "goal_analysis": None,
                            "goal_analysis_history": (),
                            "investigation": None,
                            "read_statuses": (),
                            "read_coverages": (),
                            "reference_issues": (),
                            "decision_impact": goal.expected_decision_impact,
                        }
                    )
                    session.goal_ids.add(goal.goal_id)
                    session.trace.record("verification_report", reused)
                    self.progress.record_progress(outcome="REUSED_RESULT")
                    return reused
            if (
                call.requested_operation is not None
                and session.budget.available(BudgetResource.VERIFY_STEP) == 0
            ):
                return blocked("VERIFICATION_BUDGET_EXHAUSTED", "No verification steps remain")
            assembly = self.assemble(
                session.scope, goal, call.targets, session.budget, call.requested_operation,
                cli_capture_commands,
            )
        except UnsupportedCapability as exc:
            return blocked("UNSUPPORTED", str(exc))
        except BudgetExceeded as exc:
            return blocked("BUDGET_EXCEEDED", str(exc))
        except (ContractViolation, PermissionDenied) as exc:
            return blocked("ASSIGNMENT_REJECTED", str(exc))
        assignment_session = _VerificationAssignmentSession(
            self, assembly, call, goal, context, addressed, key,
        )
        try:
            work = assignment_session.create_work()
            path = assignment_session.executable_path()
        except Exception:
            session.budget.release(assembly.assignment.budget.lease_ref)
            raise
        if not path:
            session.budget.release(assembly.assignment.budget.lease_ref)
            return blocked(
                "NO_AUTHORIZED_VERIFICATION_PATH",
                "No current Assignment material or executable reads. Select authorized sources "
                "or propose an exact allowed command within the current scope.",
            )

        budget_revision = session.budget_revision
        try:
            session.trace.append(
                "verification_assignment",
                assembly.assignment.model_dump(mode="json"),
                commit=session.persist_budget,
            )
        except Exception:
            session.budget_revision = budget_revision
            session.budget.release(assembly.assignment.budget.lease_ref)
            raise
        session.goal_ids.add(goal.goal_id)
        session.assignment_hosts.append(assembly.host)
        assignment = assembly.assignment
        session.hypothesis_bindings[assignment.assignment_ref] = tuple(
            (row.ref, row.last_revision)
            for row in context.epistemic_state.hypotheses
            if row.ref in goal.hypothesis_refs
        )
        session.assessment_hypothesis_meanings[assignment.assignment_ref] = {
            row.ref: (" ".join(row.mechanism.split()), frozenset(row.fault_targets))
            for row in context.epistemic_state.hypotheses
            if row.ref in goal.hypothesis_refs
        }

        return work

    async def execute_verification(
        self,
        action: object,
    ) -> VerificationReport:
        session = self.session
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
        result_ref = next((
            event["payload"]["goal_id"] for event in reversed(events)
            if event["kind"] == "verification_report_available"
            and event["payload"].get("requested_goal_id") == goal_id
        ), goal_id)
        if result_ref in related_reports:
            report = VerificationReport.from_journal(related_reports[result_ref])
            if not set(report.evidence_refs) <= session.active_evidence_ids():
                raise ContractViolation("VERIFICATION_REPORT_STALE")
            return report if result_ref == goal_id else report.model_copy(
                update={"reused_goal_ref": result_ref},
            )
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
            evaluation_context_ref=f"eval:{session.case.case_id}",
        )
        link = session.question_action
        session.trace.append("verification_requested", {
            "primitive": "REQUEST", "task_type": "VERIFY", "diagnosis_revision": revision,
            "goal_id": goal_id,
            "source_role": "diagnosis.general", "target_role": "diagnosis.verifier",
        })
        work = self.authorize(turn, goal, turn.verification_goal)
        report = work if isinstance(work, VerificationReport) else await work.run()
        session.trace.append("verification_report_available", {
            "primitive": "REPORT" if report.agent_reported and not report.reused_goal_ref else "STATUS",
            "task_type": "VERIFY", "diagnosis_revision": revision,
            "requested_goal_id": goal_id,
            "goal_id": report.goal_id, "assignment_ref": report.assignment_ref,
            "status": report.status.value, "stop_reason": report.stop_reason,
            "reused_goal_ref": report.reused_goal_ref,
        })
        session.question_report = None
        if link is not None and link.action == "VERIFY":
            session.question_report = report
            related = QuestionInvestigationResult(
                link=link,
                outcome="EXECUTED" if report.rounds or report.reused_goal_ref else "REJECTED",
                status=report.status.value,
                error_code=report.stop_reason,
                observation_refs=report.observation_refs,
                evidence_refs=report.evidence_refs,
                span_refs=report.span_refs,
                finding_refs=report.current_finding_refs,
                assessment_refs=report.current_assessment_refs,
                requires_disposition=True,
            )
            session.trace.append(
                "diagnosis_verification_feedback",
                {
                    "goal_id": report.goal_id,
                    "question_result": related.model_dump(mode="json"),
                },
            )
            session.record_question_result(related)
        return report


class _VerificationAssignmentSession:
    def __init__(
        self,
        runner: VerificationRunner,
        assembly: Assembly[VerificationHost],
        call: VerificationGoalProposal,
        goal: VerificationGoal,
        context: ContextPack,
        addressed: tuple[CriticalUnknownStateSummary, ...],
        key: tuple[object, ...],
    ) -> None:
        self.runner = runner
        self.assembly = assembly
        self.host = assembly.host
        self.assignment = assembly.assignment
        self.call = call
        self.goal = goal
        self.context = context
        self.addressed = addressed
        self.key = key

    def create_work(self) -> VerificationWork:
        session = self.runner.session
        self.verifier_role = "diagnosis.verifier"
        self.verifier_actor = self.assignment.assignment_ref
        self.input_ref = self.goal.route_input_evidence_ref
        bound_input = session.ledger.get(self.input_ref) if self.input_ref else None
        self.input_source = next(
            (
                row
                for row in session.committed_observations
                if bound_input is not None
                and row.observation_id == bound_input.observation_id
                and row.status is ObservationStatus.SUCCEEDED
            ),
            None,
        )

        self.verifier_access = session.local_access(
            self.verifier_actor,
            self.verifier_seconds,
            raw_role="verifier",
            access_budget=self.host.access_budget(self.assignment, ACCESS_LIMITS)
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
        self.verifier_feedback: ReadFeedback | None = None
        self.refreshed_queries: set[tuple[str, str | None, str | None]] = set()
        self.attempted_queries: set[tuple[str, str | None, str | None]] = set()

        self.delivered_verifier_evidence: set[str] = set()
        self.delivered_cognition_claims: dict[str, int] = {}
        self.delivered_cognition_structure: dict[str, str] = {}
        self.cognition_hypothesis_versions = {
            ref: row.mechanism_version for ref in self.goal.hypothesis_refs
            if (row := self.runner.session.epistemic.hypothesis(ref)) is not None
        }
        self.verifier_material_in_context: set[str] = set()
        self.consumed_material: set[str] = set()
        self.delivered_verifier_findings: dict[str, AtomicClaim] = {}
        self.delivered_verifier_assessments: set[str] = set()
        self.delivered_verifier_interpretations: dict[str, int] = {}
        self.handoff_states: list[tuple] = []
        self.verifier_pool_feedback: dict[str, tuple] = {}
        self.projected_verifier_findings: dict[str, AtomicClaim] = {}

        self.host.set_assessment_context(
            has_span=self.delivered_span,
            span_basis=lambda ref: self.delivered_span(ref, substantive=True),
            assessment_window=self.verifier_access.assessment_window
            if self.verifier_access
            else None,
            delivered_evidence_refs=lambda: self.delivered_verifier_evidence,
            delivered_finding_claims=lambda: self.delivered_verifier_findings,
            resolve_evidence=self.resolve_assessment_evidence,
            resolve_span=self.resolve_assessment_span,
            available_finding_ids=lambda: tuple(
                finding.finding_id for _, finding in self.verifier_findings()
            ),
            finding_check=self.finding_check,
            available_interpretation_refs=lambda: tuple(self.goal_interpretations()),
            interpretation_span_refs=self.grounded_interpretations,
            interpretation_basis_digests=self.interpretation_basis_digests,
            available_knowledge_refs=self.verifier_skills.knowledge_refs,
            aggregation_context=self.aggregation_context,
        )

        self.projected_knowledge: tuple[str, ...] = ()
        self.knowledge_deliveries: list[tuple[str, ...]] = []


        if self.verifier_access is not None:
            self.verifier_access.topology_devices = lambda: self.assignment.granted_scope.devices
            self.verifier_access.path_query = lambda goal: self.verifier_path(goal)
            self.verifier_access.relations = self.verifier_relations
            self.verifier_access.reasoning_graph = lambda refs: (
                self.runner.projector.reasoning_graph(
                    refs=refs,
                    assignment=self.assignment,
                    host=self.host,
                    material=self.visible_evidence(),
                    visible_spans=self.verifier_access.spans(),
                    visible_findings=tuple(finding for _, finding in self.verifier_findings()),
                )
            )
        planner = ModelVerificationPlanner(
            self.runner.model,
            self.assignment,
            self.host.runtime,
            self.context,
            record=session.trace.append,
            evidence_delivered=self.note_verifier_delivery,
            evidence_prepare=self.prepare_verifier_evidence if self.verifier_access else None,
            evidence_dispatch=self.dispatch_verifier_evidence,
            evidence_cleanup=self.clear_verifier_feedback,
            refresh_context=self.verifier_pack,
            request_read_available=lambda: READ_CLI in self.assignment.observation_operations
            and any(session.scope.admits(InvestigationTarget(device=device))
                    for device in self.assignment.granted_scope.devices),
            preflight_reads=self.preflight_reads,
            authorize_model_call=self.authorize_verifier_model_call,
            check_dispatch=self.check_verifier_dispatch,
            before_model_call=self.charge_verifier_model_call,
            remaining_assignment_resources=lambda: self.host.remaining_budget(self.assignment),
            remaining_seconds=self.verifier_seconds,
            candidate_interpretations=lambda: tuple(self.goal_interpretations().values())[:12],
            remaining_case_resources=self.remaining_case_resources,
            read_targets=self.executable_read_targets,
            reported_symptoms=self.context.diagnosis_goal.symptoms,
            formal_requested=self.call.requested_operation is not None,
            discovery_available=(
                self.runner.scoping_runner is not None
                and bool(self.executable_read_targets() or self.verifier_relations().edges)
            ),
            evidence_available=self.verifier_access is not None,
        )
        # Material identity is used for progress accounting only. Admission
        # and A.3 applicability continue to use their original authority IDs.
        self.material_keys: dict[tuple[str, str], str] = {}

        self.last_plan_records: tuple[AssessmentRecord, ...] = ()
        self.last_cognition: tuple[VerificationCognitionRecord, ...] = ()
        self.last_goal_analysis: GoalAnalysis | None = None

        self.last_findings: tuple[VerificationFinding, ...] = ()

        self.planner = planner
        worker = HypothesisVerificationAgent(
            planner=planner,
            host=self.host,
            gateway=self.assembly.gateway,
            interpreter=session.interpreter,
            max_rounds=self.runner.max_rounds,
            retry_rejected_claims=True,
            inspect_evidence=self.inspect_verifier if self.verifier_access else None,
            confirmed_material_deliveries=lambda: len(self.consumed_material),
            investigate=self.investigate,
            publish_observation=self.publish_formal_observations,
            formal_requested=self.call.requested_operation is not None,
            material_identity=self.material_identity,
            commit_verification_progress=self.checkpoint_verification_progress,
            submit_update=self.submit_update,
            submit_claims=self.submit_claims,
            request_read=self.request_verification_read,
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
        result = await self.runner.scoping_runner.discover_for_verification(
            proposal, self.assignment, self.host, permits_raw=self.permits_raw,
            permits_observation=self.permits_observation,
        )
        self.stage_verifier_handoff(result.observation_refs, result.span_refs)
        return result

    def stage_verifier_handoff(
        self, references: Sequence[str], span_refs: Sequence[str] = (),
    ) -> None:
        access = self.verifier_access
        if access is None:
            return
        locators = dict.fromkeys((observation_id, 0, None) for observation_id in references)
        for ref in span_refs:
            if (span := access.visible_span(ref)) is not None and span.stream == "stdout":
                if (span.observation_id, 0, None) not in locators or span.end_byte > MAX_WINDOW_BYTES:
                    locators[span.observation_id, span.start_byte, span.end_byte] = None
        for observation_id, start, end in locators:
            if (hint := access.archived_stdout_hint(observation_id, include_incomplete=True)) is None:
                continue
            size = min(hint["captured_bytes"], MAX_WINDOW_BYTES)
            state = access.prepare_handoff(observation_id, size if end is None else end, start=start)
            if state is not None and state[0].get("windows"):
                self.handoff_states.append(state)

    def start_verification(self) -> None:
        session = self.runner.session
        session.trace.append("verification_started", {
            "assignment_ref": self.assignment.assignment_ref, "goal_id": self.goal.goal_id,
        })
        access = self.verifier_access
        if access is None or not self.call.evidence_handoff_requested or not access.raw_turn_capacity():
            return
        refs = {ref: index for index, ref in enumerate(self.goal.evidence_refs)}
        self.stage_verifier_handoff([
            row.observation_id
            for row in sorted(self.visible_evidence(), key=lambda row: refs.get(row.evidence_id, len(refs)))
            if row.evidence_id in refs and row.fact.get("kind") == "raw_cli"
        ])

    def clear_verifier_feedback(self) -> None:
        if self.verifier_access:
            self.verifier_access.discard_feedback()
        self.verifier_pool_feedback.clear()
        self.handoff_states.clear()

    def prepare_verifier_evidence(
        self, payload: dict, results: dict[str, dict], invocation: str,
        fits: Callable[[dict], bool],
    ) -> list[dict]:
        access = self.verifier_access
        assert access is not None
        feedbacks = []
        if direct := access.take_feedback(consume=False):
            prepared = access.prepare_delivery(direct, invocation)
            payload["evidence_access_feedback"] = prepared
            feedbacks.append(prepared)
        for call_id, result in results.items():
            if (state := self.verifier_pool_feedback.get(call_id)) is None:
                continue
            feedback = access.revalidate_detached(state, f"{invocation}:{call_id}")[0]
            if feedback.get("windows"):
                feedback = {**feedback, "windows": [
                    {**window, "tool_call_id": call_id} for window in feedback["windows"]
                ]}
            result["evidence_access_feedback"] = feedback
            feedbacks.append(feedback)
        for index, state in enumerate(self.handoff_states):
            prepared = access.revalidate_detached(state, f"{invocation}:handoff:{index}")[0]
            feedbacks.append({**prepared, "_projection_source": "HANDOFF"})

        def fits_windows(windows: list[dict]) -> bool:
            if windows:
                payload["evidence_working_set"] = windows
            else:
                payload.pop("evidence_working_set", None)
            return fits(payload)

        windows = access.select_working_set(
            feedbacks, fits=fits_windows, terminal=payload.get("execution_phase") == "CLOSING",
        )
        if windows:
            payload["evidence_working_set"] = windows
        else:
            payload.pop("evidence_working_set", None)
        raw_cost = access.raw_bytes({"windows": windows}) + sum(
            access.projection_bytes(row) for row in feedbacks
        )
        remaining = access.remaining()
        assignment_budget = payload["progress"]["remaining_budget"]
        case_budget = payload.get("remaining_case_resources", {})
        for resource in (BudgetResource.MODEL_RAW_BYTES, BudgetResource.ARCHIVE_SCAN_BYTES):
            if resource in remaining:
                if resource in assignment_budget:
                    assignment_budget[resource] = remaining[resource]
                if resource in case_budget:
                    case_budget[resource] = self.remaining_case_resources().get(resource, 0)
        for budget in (assignment_budget, case_budget):
            if BudgetResource.MODEL_RAW_BYTES.value in budget:
                budget[BudgetResource.MODEL_RAW_BYTES.value] -= raw_cost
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
        if not self.host.remaining_budget(self.assignment).get("NETWORK_READ", 0):
            return {}
        gateway = self.runner.probe_gw
        return self.host.executable_read_targets(
            self.assignment, cli_candidates=gateway.cli_command_examples,
            admit_cli=gateway.admit_cli_request,
            require_network_view=self.runner.session.require_available_network_view,
        )

    def executable_path(self) -> bool:
        resources = self.host.remaining_budget(self.assignment)
        if resources.get("NETWORK_READ", 0) and self.executable_read_targets():
            return True
        if self.call.requested_operation is not None and resources.get("VERIFY_STEP", 0):
            return True
        records = self.visible_evidence()
        if any(row.fact.get("kind") not in {"raw_cli", *ROUTE_PROJECTION_KINDS} for row in records):
            return True
        if self.verifier_findings():
            return True
        if not self.verifier_access or not resources.get("EVIDENCE_ACCESS", 0):
            return False
        if self.verifier_relations().edges:
            return True
        scan_budget = resources.get("ARCHIVE_SCAN_BYTES", 0)
        if not resources.get("MODEL_RAW_BYTES", 0) or not scan_budget:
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
                or (
                    stream == "stdout"
                    and row.request is not None
                    and row.request.operation == READ_CLI
                    and self.host.has_cli_capture_grant(self.assignment, row.request)
                )
                or (stream == "stdout" and capture_is_exact(row))
            )
        )

    def observation_is_fresh(self, row: ObservationRecord, now: datetime | None = None) -> bool:
        now = self.host.now() if now is None else now
        return (
            now - timedelta(seconds=self.runner.read_coordinator.read_wall_time_seconds)
            <= row.collected_at
            <= now
        )

    def visible_rows(self) -> tuple[ObservationRecord, ...]:
        session = self.runner.session
        return tuple(row for row in session.committed_observations if self.permits_observation(row))

    def resolve_assessment_evidence(
        self, ref: str, field: str, *, delivered: bool = True,
    ) -> EvidenceRecord:
        session = self.runner.session
        session.refresh_projection_evidence()
        record = session.ledger.get(ref)
        source = next((row for row in session.committed_observations if record is not None
                       and row.observation_id == record.observation_id), None)
        special_input = ref == self.input_ref and self.input_source is not None
        if special_input:
            source = self.input_source
        return resolve_evidence(
            session.case.case_id, field, ref, record, source, epochs=session.epochs,
            active=(not session.ledger.invalidations(ref) and source is not None
                    and self.observation_is_fresh(source)
                    and (record is None or record.fact.get("kind") not in ROUTE_PROJECTION_KINDS
                         or self.verifier_access is not None
                         and self.verifier_access.projection_is_current(record))),
            permitted=lambda row: special_input or self.permits_observation(row),
            delivered=not delivered or ref in self.delivered_verifier_evidence,
        )[0]

    def resolve_assessment_span(self, ref: str, field: str) -> None:
        if self.verifier_access is None:
            raise ReferenceIssue("EVIDENCE_SPAN", "OUTSIDE_SCOPE", field, ref)
        self.verifier_access.resolve_span(ref, field, delivered=True)

    def reusable_assessments(self) -> dict[str, AssessmentRecord]:
        session = self.runner.session
        current = dict(session.hypothesis_bindings.get(self.assignment.assignment_ref, ()))
        if not current:
            return {}
        records = {}
        for host, assignment in session.completed_assessments.values():
            prior = dict(session.hypothesis_bindings[assignment.assignment_ref])
            if not prior or any(current.get(ref) != revision for ref, revision in prior.items()):
                continue
            outcome = host.assessment_projection(assignment)
            if outcome is None or assignment.granted_scope.revision != self.assignment.granted_scope.revision:
                continue
            if not assignment.granted_scope.devices <= self.assignment.granted_scope.devices:
                continue
            for row in host.current_assessments(assignment):
                if (
                    row.argument and (
                        row.argument.coverage == "PREMISE_ONLY"
                        or row.argument.premise_conflict is not None
                    )
                    and row.assessment_id in outcome.applicable_assessment_refs
                    and row.proposal.assessment != "UNDETERMINED"
                ):
                    records[row.assessment_id] = row
        return records

    def ground_verification_basis(self, ref: str | EvidenceQuote, field: str) -> Grounding:
        session = self.runner.session
        quoted_evidence = None
        if isinstance(ref, EvidenceQuote):
            if ref.source.startswith("ev:"):
                self.resolve_assessment_evidence(ref.source, field + ".source")
                quoted_evidence = ref.source
            if self.verifier_access is None:
                raise ContractViolation(f"QUOTE_SOURCE_UNAVAILABLE: {field}.source")
            ref = self.verifier_access.quote_span(ref, field).span_id
        if ref in self.delivered_verifier_assessments:
            row = self.reusable_assessments().get(ref)
            if row is not None:
                sources = [self.ground_verification_basis(item, field) for item in (
                    *row.grounding_span_refs, *row.proposal.finding_refs,
                )]
                span_origins = {
                    oid for basis in sources if basis.spans for oid in basis.observations
                }
                for item in row.proposal.evidence_refs:
                    evidence = session.ledger.get(item)
                    if (
                        evidence
                        and evidence.fact.get("kind") == "raw_cli"
                        and evidence.observation_id in span_origins
                    ):
                        self.resolve_assessment_evidence(item, field)
                        sources.append(
                            Grounding(
                                item, evidence=(item,), observations=(evidence.observation_id,)
                            )
                        )
                    else:
                        sources.append(self.ground_verification_basis(item, field))
                return Grounding(
                    ref,
                    evidence=tuple(dict.fromkeys(ref for source in sources for ref in source.evidence)),
                    spans=tuple(dict.fromkeys(ref for source in sources for ref in source.spans)),
                    findings=tuple(dict.fromkeys(ref for source in sources for ref in source.findings)),
                    observations=tuple(dict.fromkeys(ref for source in sources for ref in source.observations)),
                    objects=tuple(dict.fromkeys(ref for source in sources for ref in source.objects)),
                )
        if ref.startswith("ev:"):
            self.resolve_assessment_evidence(ref, field)
            row = session.ledger.get(ref)
            assert row is not None
            observations = self.visible_rows()
            if self.input_source is not None:
                observations = (*observations, self.input_source)
            source = next((item for item in observations if item.observation_id == row.observation_id), None)
            if source is None:
                raise ContractViolation(f"VERIFICATION_BASIS_OUTSIDE_ASSIGNMENT: {field}")
            if row.fact.get("kind") == "raw_cli":
                raise ContractViolation(
                    f'RAW_BASIS_REQUIRES_QUOTE: {field}: Use {{"source": observation_id, '
                    '"quote": exact_stdout} from a delivered window, or cite a delivered '
                    'substantive span ID.'
                )
            domain = observed_absence_domain(row)
            return Grounding(
                ref, evidence=(ref,), observations=(row.observation_id,),
                objects=(row.subject_key, source.device),
                absence_domains=(domain,) if domain else (),
                comparison_objects=(row.subject_key, source.device),
            )
        if ref in self.delivered_verifier_findings:
            finding = next((
                row for _, row in self.verifier_findings() if row.finding_id == ref
                and row.assertion_truth in {TruthValue.TRUE, TruthValue.FALSE}
            ), None)
            if finding is not None:
                rows = [self.ground_verification_basis(item, field) for item in finding.evidence_refs]
                return Grounding(
                    ref, findings=(ref,),
                    evidence=tuple(dict.fromkeys(item for row in rows for item in row.evidence)),
                    spans=tuple(dict.fromkeys(item for row in rows for item in row.spans)),
                    observations=tuple(dict.fromkeys(item for row in rows for item in row.observations)),
                    objects=tuple(dict.fromkeys(item for row in rows for item in row.objects)),
                    comparison_objects=tuple(
                        dict.fromkeys(item for row in rows for item in row.comparison_objects)
                    ),
                )
        if self.verifier_access and ref.startswith("span:"):
            span = ref
            source = self.verifier_access.assessment_span_source(span, substantive=True)
            if source is not None and self.observation_is_fresh(source):
                return Grounding(
                    span, evidence=(quoted_evidence,) if quoted_evidence else (),
                    spans=(span,), observations=(source.observation_id,),
                    objects=(source.device, *(
                        row.subject_key for row in self.visible_evidence()
                        if row.observation_id == source.observation_id
                    )),
                )
        raise ContractViolation(f"VERIFICATION_BASIS_NOT_CURRENT_OR_DELIVERED: {field}")

    def submit_update(self, action: SubmitVerificationUpdate) -> tuple[bool, dict[str, str]]:
        self.check_verifier_context()
        visible = self.goal_interpretations()

        def claim_subject(ref: str) -> tuple[str, int] | None:
            row = visible.get(ref)
            if row is None or self.delivered_verifier_interpretations.get(ref) != row["revision"]:
                return None
            return row["claim_text"], row["revision"]

        def conflict_revision(ref: str) -> int | None:
            if ref == self.goal.mechanism_subject:
                return self.goal.mechanism_revision
            claim = claim_subject(ref)
            return claim[1] if claim else None

        try:
            update = stage_verification_update(
                self.assignment, action, self.host.assessments(self.assignment),
                self.host.cognition(self.assignment), self.host.now(),
                self.ground_verification_basis,
                conflict_revision,
                tuple(item.symptom_id for item in self.context.diagnosis_goal.symptoms),
                claim_subject=claim_subject,
                recheck_evidence=self.resolve_assessment_evidence,
                reviewable_conflicts={
                    ref: row for ref, row in self.reusable_assessments().items()
                    if ref in self.delivered_verifier_assessments
                    and row.argument and row.argument.premise_conflict
                } if any(row.reviewed_conflict_refs for row in action.assessments) else None,
            )
            changed = self.host.commit_update(
                self.assignment, update, self.checkpoint_verification_progress,
            )
            return changed, update.aliases
        finally:
            if self.verifier_access is not None:
                self.verifier_access.discard_assessment_windows()

    def cognition_material(self, ref: str, field: str, *, delivered: bool = False) -> str:
        if topology_ref(ref):
            basis = self.verifier_relations().citation_basis().get(ref)
            if basis is None:
                raise ReferenceIssue("STRUCTURE", "NOT_CURRENT_OR_DELIVERED", field, ref)
            stamp = topology_version(basis)
            if delivered and self.delivered_cognition_structure.get(ref) != stamp:
                raise ReferenceIssue("STRUCTURE", "NOT_CURRENT_OR_DELIVERED", field, ref)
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
        row = self.resolve_assessment_evidence(ref, field, delivered=delivered)
        if row.fact.get("kind") == "raw_cli":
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

        return commit_cognition(
            session, action, producer=Producer(
                role="diagnosis.verifier", assignment_ref=self.assignment.assignment_ref,
            ),
            tool_call=(invocation, call_id), revision=self.goal.diagnosis_revision,
            resolve_material=lambda ref, field: self.cognition_material(ref, field, delivered=True),
            current_material=self.cognition_material,
            delivered_claims=self.delivered_cognition_claims,
            assigned_hypotheses=self.cognition_hypothesis_versions,
            validate_transaction=validate_transaction,
        )

    def request_verification_read(self, action: RequestVerificationRead) -> tuple[bool, str]:
        self.check_verifier_context()
        session = self.runner.session
        request, _ = self.runner.probe_gw.admit_cli_request(ReadRequest(
            case_id=session.case.case_id, request_id=f"verification-grant:{uuid4().hex}",
            task_ref=self.assignment.assignment_ref, operation=READ_CLI,
            device=action.read.device.upper(), args={"command": action.read.command},
        ))
        changed = self.host.grant_cli(self.assignment, request, lambda: session.trace.append(
            "verification_read_granted",
            {
                "assignment_ref": self.assignment.assignment_ref, "goal_id": self.goal.goal_id,
                "device": request.device, "command": request.args["command"],
                "reason": action.reason, "scope_revision": self.assignment.granted_scope.revision,
            },
            commit=lambda tx: session.require_current_read_context(tx, ()),
        ))
        return changed, request.args["command"]

    def preflight_reads(self, actions: tuple) -> None:
        session = self.runner.session
        archive_only = all(isinstance(action, InspectEvidenceAction) for action in actions)
        observations = {row.observation_id for row in self.visible_rows()}
        for action in actions:
            if isinstance(action, InspectEvidenceAction):
                query = action.request.root
                if getattr(query, "ref", "").startswith("local:") or (
                    self.verifier_access is not None and not self.verifier_access.knows_cursor(action.request)
                ):
                    raise ContractViolation("VERIFICATION_BATCH_REQUIRES_INDEPENDENT_ARCHIVE_QUERIES")
                if not archive_only:
                    if isinstance(query, (ReadEvidenceAction, SearchEvidenceAction, SelectStructureAction)):
                        if not set(query.observation_ids) <= observations:
                            raise PermissionDenied("VERIFICATION_BATCH_OBSERVATION_NOT_VISIBLE")
                    elif isinstance(query, InspectMaterialAction):
                        visible = observations | {row.evidence_id for row in self.visible_evidence()}
                        visible.update(row.assessment_id for row in self.host.current_assessments(self.assignment))
                        if self.verifier_access is not None:
                            visible.update(row.span_id for row in self.verifier_access.spans(limit=None))
                        if query.ref not in visible:
                            raise PermissionDenied("VERIFICATION_BATCH_REFERENCE_NOT_VISIBLE")
                continue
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
                continue
            if not self.host.permits_acquisition(self.assignment, request):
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
            if (
                row.observation_id in observations
                or (
                    row.evidence_id == self.input_ref
                    and self.input_source is not None
                    and self.observation_is_fresh(self.input_source)
                )
            )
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

    def verifier_findings(self) -> tuple[tuple[AtomicClaim, VerificationFinding], ...]:
        session = self.runner.session
        own = tuple(
            (claim, finding)
            for finding in self.assembly.findings.all()
            if (claim := self.host.claim_for_finding(finding.finding_id)) is not None
        )
        scoped = self.host.scoped_findings(self.assignment, session.current_pairs())
        return (
            *scoped,
            *(
                (claim, finding)
                for claim, finding in own
                if self.host.current_findings(self.assignment, ((claim, finding),))
            ),
        )

    def finding_check(self, item: AssessmentPremise) -> bool:
        applicable = {
            finding.finding_id
            for claim, finding in self.verifier_findings()
            if item.finding_claim is None or claim == item.finding_claim
        }
        return set(item.finding_refs) <= applicable

    def delivered_span(self, ref: str, *, substantive: bool = False) -> bool:
        return self.verifier_access is not None and self.verifier_access.delivered_span(
            ref,
            substantive=substantive,
        )

    def goal_interpretations(self) -> dict[str, dict]:
        session = self.runner.session
        evidence = {row.evidence_id for row in self.visible_evidence()}
        rows = tuple(
            row
            for row in session.epistemic.interpretations()
            if set(row["hypothesis_refs"]).intersection(self.goal.hypothesis_refs)
            and session.epistemic.interpretation_is_current(row["ref"], row["revision"])
            and set(row["evidence_refs"]) <= evidence
            and all(
                self.verifier_access and self.verifier_access.has_span(ref)
                for ref in row["span_refs"]
            )
        )
        allowed: dict[str, dict] = {}
        while True:
            before = len(allowed)
            for row in rows:
                if all(dep in allowed for dep in row["depends_on_interpretations"]):
                    allowed[row["ref"]] = row
            if len(allowed) == before:
                return allowed

    def grounded_interpretations(self) -> dict[str, set[str]]:
        rows = self.goal_interpretations()
        grounded: dict[str, set[str]] = {}
        while True:
            before = len(grounded)
            for ref, row in rows.items():
                spans = row["span_refs"]
                dependencies = row["depends_on_interpretations"]
                if (
                    ref not in grounded
                    and (spans or dependencies)
                    and not row["unresolved_preconditions"]
                    and all(self.delivered_span(span, substantive=True) for span in spans)
                    and all(dep in grounded for dep in dependencies)
                ):
                    grounded[ref] = {
                        *spans,
                        *(span for dep in dependencies for span in grounded[dep]),
                    }
            if len(grounded) == before:
                return grounded

    def interpretation_basis_digests(self) -> dict[str, str]:
        digests: dict[str, str] = {}
        for ref, row in self.goal_interpretations().items():
            parents = {parent: digests[parent] for parent in row["depends_on_interpretations"]}
            manifest = dumps((row, parents), sort_keys=True, separators=(",", ":"))
            digests[ref] = sha256(manifest.encode()).hexdigest()
        return digests

    def aggregation_context(
        self,
        records: tuple[AssessmentRecord, ...],
        now: datetime,
    ) -> AssessmentContext:
        session = self.runner.session
        applicable = (
            session.case.case_id == self.goal.case_id
            and session.case.task.revision == self.assignment.granted_scope.task_contract_revision
            and session.scope.revision == self.assignment.granted_scope.revision
        )
        if applicable and session.store is not None:
            with session.store.transaction(write=False) as tx:
                applicable = tx.get(session.case.case_id).task == session.case.task
        # A changed assignment invalidates the assessment, not necessarily
        # its evidence. Keep material checks independent of applicability.
        if not records:
            return AssessmentContext(session.scope.revision, applicable)

        # Current assessment uses the Case's configured read horizon, anchored
        # to physical collection. Finishing the subtask does not renew that clock.
        observations = {row.observation_id: row for row in self.visible_rows()}
        if self.input_source is not None:
            observations[self.input_source.observation_id] = self.input_source
        issues: dict[str, str] = {}
        times: dict[str, datetime] = {}
        versions: dict[str, tuple[str | None, str | None]] = {}

        def usable(ref: str, source: ObservationRecord) -> bool:
            if not self.observation_is_fresh(source, now):
                issues[ref] = "OBSERVATION_OUTSIDE_FRESHNESS_WINDOW"
                return False
            if any(
                expected is not None and source.payload.get(key) != expected
                for key, expected in session.epochs.model_dump().items()
            ):
                issues[ref] = "OBSERVATION_EPOCH_NOT_CURRENT"
                return False
            times[source.observation_id] = source.collected_at
            config_epoch = source.payload.get("config_epoch")
            state_epoch = source.payload.get("state_epoch")
            versions[source.observation_id] = (
                config_epoch if isinstance(config_epoch, str) else None,
                state_epoch if isinstance(state_epoch, str) else None,
            )
            return True

        spans = {}
        if self.verifier_access:
            span_refs = {ref for record in records for ref in record.grounding_span_refs}
            for ref in sorted(span_refs):
                source = self.verifier_access.assessment_span_source(ref)
                if source is not None and usable(ref, source):
                    spans[ref] = source.observation_id

        pairs = self.verifier_findings()
        evidence = {}
        absence_domains = {}
        evidence_refs = {
            *(ref for record in records for ref in record.proposal.evidence_refs),
            *(ref for _, finding in pairs for ref in finding.evidence_refs),
        }
        for row in self.visible_evidence():
            if row.evidence_id not in evidence_refs:
                continue
            source = observations[row.observation_id]
            if row.version.observed_at != source.collected_at or any(
                expected is not None and actual != expected
                for expected, actual in (
                    (session.epochs.config_epoch, row.version.config_epoch),
                    (session.epochs.state_epoch, row.version.state_epoch),
                )
            ):
                issues[row.evidence_id] = "EVIDENCE_VERSION_NOT_CURRENT"
                continue
            if usable(row.evidence_id, source):
                evidence[row.evidence_id] = source.observation_id
                if domain := observed_absence_domain(row):
                    absence_domains[row.evidence_id] = domain

        interpretations = self.grounded_interpretations()
        current_claims = self.goal_interpretations()
        assessment_issues = {
            record.assessment_id: ("VERIFICATION_SUBJECT_REVISION_CHANGED",)
            for record in records if record.argument and record.argument.subject_revision is not None
            and current_claims.get(record.argument.subject_ref, {}).get("revision")
            != record.argument.subject_revision
        }
        return AssessmentContext(
            scope_revision=session.scope.revision,
            assignment_applicable=applicable,
            spans=spans,
            evidence=evidence,
            interpretations={
                ref: tuple(sorted(closure))
                for ref, closure in interpretations.items()
                if closure <= spans.keys()
            },
            interpretation_basis_digests=self.interpretation_basis_digests(),
            findings=tuple(
                (claim, finding)
                for claim, finding in pairs
                if set(finding.evidence_refs) <= evidence.keys()
            ),
            absence_domains=absence_domains,
            observation_times=times,
            observation_epochs=versions,
            material_issues=issues,
            assessment_issues=assessment_issues,
        )

    def note_verifier_delivery(self, payload: dict, results: tuple[dict, ...], invocation: str) -> None:
        context = payload.get("context", {})
        note_claim_delivery(self.delivered_cognition_claims, context.get("cognition_graph"))
        topology = context.get("topology") or {}
        projections = [topology, *(
            feedback for result in (payload, context, *results)
            if isinstance(feedback := result.get("evidence_access_feedback"), dict)
            and feedback.get("operation") == "query_topology"
        )]
        if any(projections):
            current = self.verifier_relations().citation_basis()
            for projection in projections:
                for node in (*projection.get("nodes", ()), *projection.get("edges", ()), projection.get("node")):
                    if isinstance(node, dict) and node.get("id") in current:
                        self.delivered_cognition_structure[node["id"]] = topology_version(current[node["id"]])
        self.delivered_verifier_interpretations.update(
            (row["ref"], row["revision"]) for row in payload.get("candidate_interpretations", ())
        )
        self.delivered_verifier_assessments.update(
            row["ref"] for row in context.get("authorized_investigation", {}).get(
                "reusable_local_assessments", (),
            )
        )
        self.verifier_material_in_context = {
            row["evidence_id"] for row in context.get("evidence_summary", [])
            if row.get("fact") and row.get("active", True) and row.get("epoch_match") != "MISMATCH"
        }
        if self.verifier_access is not None:
            windows = payload.get("evidence_working_set", [])
            new_refs = list(self.verifier_access.confirm_working_set(invocation, windows))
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
            and (fact := row.get("fact"))
            and (fact.get("kind") != "raw_cli" or (
                self.verifier_access
                and self.verifier_access.delivered_answer_receipts(row["observation_id"])
            ))
        )
        sent_findings = {
            row["finding"]["finding_id"] for row in context.get("finding_summary", [])
        } | {
            row["finding_id"] for row in payload.get("progress", {}).get("findings", [])
            if row["finding_id"] in payload.get("progress_finding_claims", {})
        }
        self.delivered_verifier_findings.update(
            (ref, claim) for ref, claim in self.projected_verifier_findings.items()
            if ref in sent_findings
        )
        if isinstance(feedback, dict) and feedback.get("active") is True:
            normalized = feedback.get("normalized_evidence")
            if (isinstance(normalized, dict) and normalized.get("fact")
                    and feedback.get("epoch_match") != "HISTORICAL"):
                self.delivered_verifier_evidence.add(normalized["evidence_id"])
                self.verifier_material_in_context.add(normalized["evidence_id"])
        if context.get("knowledge_slices") and self.projected_knowledge and (
            not self.knowledge_deliveries
            or self.knowledge_deliveries[-1] != self.projected_knowledge
        ):
            self.knowledge_deliveries.append(self.projected_knowledge)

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

    def verifier_path(self, goal: PathGoal | None) -> PathResult:
        if goal is None:
            raise ContractViolation("PATH_GOAL_REQUIRED")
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
        records = self.visible_evidence()
        for row in records:
            # Archive-backed projections are delivered by EvidenceAccess with
            # an actor-specific acknowledgement and byte budget.
            if row.fact.get("kind") not in ROUTE_PROJECTION_KINDS:
                material.append_once(row)
        catalog, omitted_catalog = self.verifier_skills.catalog()
        slices, omitted_slices = self.verifier_skills.slices()
        self.projected_knowledge = tuple(
            self.verifier_skills.canonical_ref(item) for item in slices
        )
        feedback = self.verifier_feedback
        applicable_pairs = self.verifier_findings()
        if feedback is not None and self.verifier_access is not None:
            feedback = feedback.model_copy(
                update={
                    "archived_stdout": self.verifier_access.archived_stdout_hint(
                        feedback.observation_id
                    ),
                }
            )
        scoped_observations = {row.observation_id for row in self.visible_rows()}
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
            context=session.case_context,
            network_view=session.network_context,
            ledger=material,
            capabilities=session.capabilities,
            budget=session.budget,
            budget_stage="VERIFICATION",
            epochs=session.epochs,
            findings=applicable_pairs,
            observations=self.visible_rows(),
            relation_projection=self.verifier_relations(raw_material=topology_sources),
            permitted_context_material=permitted_context_material,
            read_feedback=feedback,
            skill_catalog=catalog,
            omitted_skills=omitted_catalog,
            knowledge_slices=slices,
            omitted_knowledge_slices=omitted_slices,
            skill_feedback=self.verifier_skills.take_feedback(),
            retained_spans=self.verifier_access.spans(limit=None) if self.verifier_access else (),
            focus=ContextPackFocus(
                object_hints=tuple(sorted(self.assignment.granted_scope.devices)),
                evidence_max_items=24,
                evidence_detail_ids=tuple(
                    ref
                    for ref in (
                        *self.goal.evidence_refs,
                        *(self.verifier_feedback.evidence_refs if self.verifier_feedback else ()),
                        self.goal.route_input_evidence_ref,
                    )
                    if ref and material.get(ref) is not None
                ),
            ),
        )
        raw_sources = {
            row.observation_id for row in self.visible_rows()
            if self.verifier_access and self.verifier_access.archived_stdout_hint(
                row.observation_id, include_incomplete=True,
            ) is not None
        }
        raw_text_devices = sorted({
            row.device for row in self.visible_rows() if row.observation_id in raw_sources
        })
        goal_material = {
            row.evidence_id: (
                "STRUCTURED" if row.fact.get("kind") != "raw_cli"
                else "ARCHIVE_INSPECTABLE" if row.observation_id in raw_sources
                else "RAW_CAPTURE_OUTSIDE_ASSIGNMENT" if any(
                    origin.observation_id == row.observation_id and not self.permits_raw(origin)
                    for origin in self.visible_rows()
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
        self.projected_verifier_findings = {
            row.finding.finding_id: row.claim for row in result.finding_summary
        }
        delegated = self.runner.projector.current_epistemic()
        assigned_refs = set(self.goal.hypothesis_refs)
        relevant_refs = assigned_refs | {
            row.ref for row in delegated.hypotheses if assigned_refs.intersection(row.alternative_to)
        } | {
            ref for row in delegated.hypotheses if row.ref in assigned_refs
            for ref in row.alternative_to
        }
        result = result.model_copy(
            update={
                "epistemic_state": delegated.model_copy(
                    update={
                        "interpretations": (),
                        "hypotheses": tuple(
                            HypothesisStateSummary(
                                ref=row.ref,
                                mechanism=row.mechanism,
                                assessment="PROPOSED",
                                last_revision=row.last_revision,
                                unresolved_preconditions=row.unresolved_preconditions,
                                alternative_to=tuple(
                                    ref
                                    for ref in row.alternative_to
                                    if ref in relevant_refs
                                ),
                            )
                            for row in delegated.hypotheses
                            if row.ref in relevant_refs
                        ),
                        "critical_unknowns": (),
                    }
                )
            }
        )
        return result.model_copy(
            update={
                "authorized_investigation": {
                    "network_view_capabilities": session.network_view_capabilities(
                        lambda row: self.permits_observation(row) and self.observation_is_fresh(row),
                    ),
                    "reusable_local_assessments": [
                        {
                            "ref": ref, "statement": row.proposal.statement,
                            "judgment": row.proposal.assessment,
                            **({"contested_subject": row.argument.premise_conflict.invalidated_ref}
                               if row.argument and row.argument.premise_conflict else {}),
                        }
                        for ref, row in self.reusable_assessments().items()
                        if set(row.proposal.evidence_refs) <= {item.evidence_id for item in records}
                        and set(row.grounding_span_refs) <= {
                            item.span_id for item in result.retained_spans
                        }
                        and set(row.proposal.finding_refs) <= self.projected_verifier_findings.keys()
                    ][:8],
                },
                "reasoning_graph": (
                    self.runner.projector.reasoning_graph(
                        assignment=self.assignment, host=self.host,
                        material=tuple(row for row in records if (
                            row.fact.get("kind") not in ROUTE_PROJECTION_KINDS
                            or row.evidence_id in self.delivered_verifier_evidence
                        )),
                        visible_spans=result.retained_spans,
                        visible_findings=tuple(finding for _, finding in applicable_pairs),
                    )
                ),
                "cognition_graph": cognition_view(
                    session.epistemic, self.cognition_material,
                    hypothesis_refs=self.goal.hypothesis_refs,
                    assignment_ref=self.assignment.assignment_ref,
                ) if session.epistemic.has_cognition else None,
                "evidence_access_options": (
                    {
                        "available": True,
                        "raw_text_authorized": bool(raw_text_devices),
                        "raw_text_devices": raw_text_devices,
                        "goal_material_access": goal_material,
                        "omitted_goal_material": omitted_goal_material,
                        "delivered_evidence_refs": sorted(
                            self.delivered_verifier_evidence & {row.evidence_id for row in records}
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
                        "get_reasoning_graph": True,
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
                    budget=None,
                    gateway=gateway,
                    observations=observations,
                    remaining_seconds=seconds,
                    task_ref=self.assignment.assignment_ref,
                )
            if not self.host.permits_acquisition(self.assignment, admitted.request):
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
        return self.verifier_feedback

    def stage_loc_rib_projection(self, feedback: ReadFeedback) -> None:
        if (
            self.verifier_access is not None and feedback.request.operation == READ_BGP_ROUTE
            and feedback.status is ObservationStatus.SUCCEEDED
            and (capture := feedback.capture_scope) is not None
            and capture.get("capture") == "PREFIX_AND_MORE_SPECIFICS"
            and capture.get("requested_semantics") == "exact_prefix"
        ):
            self.inspect_verifier(EvidenceAction(root=InspectMaterialAction(
                ref=feedback.observation_id,
            )))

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
        if feedback.get("status") in {"REUSED", "ALREADY_IN_CONTEXT"}:
            return "REUSED"
        if feedback.get("status") in {"OK", "PARTIAL"} and feedback.get("windows"):
            return True
        return rejection or (progress or self.verifier_access.used_spans != prior_spans)

    def persist_formal_material(self, tx: DomainTransaction) -> None:
        session = self.runner.session
        self.runner.read_coordinator.persist_material(
            tx, session.case.case_id, self.assembly.observations, session.ledger
        )

    def publish_formal_observations(self) -> None:
        session = self.runner.session
        known = {row.observation_id for row in session.committed_observations}
        rows = tuple(
            row
            for row in self.assembly.observations.all_for_case(session.case.case_id)
            if row.observation_id not in known
        )
        if rows:
            session.trace.append(
                "verification_formal_observation",
                {
                    "assignment_ref": self.assignment.assignment_ref,
                    "observation_refs": [row.observation_id for row in rows],
                },
                commit=self.persist_formal_material,
            )
            session.committed_observations.extend(rows)

    def remaining_case_resources(self) -> dict[str, int]:
        session = self.runner.session
        local = self.host.remaining_budget(self.assignment)
        return {
            resource.value: session.budget.available(resource) + local.get(resource.value, 0)
            for resource in session.budget.limits
        }

    def check_verifier_dispatch(self) -> None:
        self.host.authorize_turn(self.assignment)
        self.check_verifier_context()
        if self.verifier_seconds() <= 0:
            raise TimeoutError

    def authorize_verifier_model_call(self) -> None:
        self.check_verifier_dispatch()
        self.runner.session.refresh_projection_evidence()
        if self.host.remaining_budget(self.assignment).get(BudgetResource.LLM_CALL.value, 0) <= 0:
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

    def checkpoint_verification_progress(self) -> None:
        session = self.runner.session
        records = self.host.assessments(self.assignment)
        analysis = self.host.goal_analysis(self.assignment)
        findings = self.assembly.findings.all()
        cognition = self.host.cognition(self.assignment)
        if (
            records == self.last_plan_records
            and cognition == self.last_cognition
            and analysis == self.last_goal_analysis
            and findings == self.last_findings
        ):
            return
        checkpoint = self.capture_checkpoint(records, "CHECKPOINT")
        event = (
            "verification_finding_committed"
            if findings != self.last_findings
            else "verification_assessment_committed"
        )
        binding = {"assignment_ref": self.assignment.assignment_ref, "goal_id": self.goal.goal_id}
        budget_revision = session.budget_revision
        try:
            session.trace.append(
                event,
                {
                    **binding,
                    "finding_refs": list(checkpoint.finding_claims),
                    "assessment_refs": [record.assessment_id for record in records],
                    "cognition_refs": [row.ref for row in cognition],
                    "storage": "SQLITE" if session.store is not None else "IN_MEMORY",
                    "obligations": [
                        row.model_dump(mode="json")
                        for row in self.host.obligations(self.assignment)
                    ],
                },
                commit=lambda tx: self.persist_verification(tx, checkpoint, None),
                authority=checkpoint.model_dump(mode="json", exclude={"knowledge"}),
            )
        except Exception as error:
            session.budget_revision = budget_revision
            try:
                session.trace.append(
                    "verification_persistence_error",
                    {
                        **binding,
                        "operation": event,
                        "error_type": type(error).__name__,
                    },
                )
            except Exception as audit_error:
                error.add_note(f"Could not record persistence error: {type(audit_error).__name__}")
            raise RuntimeError("VERIFICATION_PERSISTENCE_ERROR") from error
        if self.verifier_access is not None:
            self.verifier_access.assessment_windows_committed(
                {ref for record in records for ref in record.grounding_span_refs}
                | {ref for row in cognition for ref in row.field_basis_refs if ref.startswith("span:")}
            )
        self.last_plan_records = records
        self.last_cognition = cognition
        self.last_goal_analysis = analysis
        self.last_findings = findings

    def persist_verification(
        self,
        tx: DomainTransaction,
        checkpoint: EpistemicCommit,
        report: VerificationReport | None,
    ) -> None:
        session = self.runner.session
        if self.verifier_access is not None and checkpoint.termination == "CHECKPOINT":
            session.require_current_read_context(tx, ())
            self.verifier_access.commit_assessment_windows(
                tx, {ref for record in checkpoint.records for ref in record.grounding_span_refs}
                | {ref for row in checkpoint.cognition for ref in row.field_basis_refs if ref.startswith("span:")}
            )
        self.persist_formal_material(tx)
        topology = tx.topology(session.case.case_id)
        tx.replace_topology(topology, topology.ingest(self.assembly.host.relations))
        for finding in self.assembly.findings.all():
            tx.append_finding(session.case.case_id, finding)
        checkpoint.validate_commit(tx, report)
        session.persist_budget(tx)

    def capture_checkpoint(
        self,
        records: tuple[AssessmentRecord, ...],
        termination: Literal[
            "REPORTED",
            "INTERRUPTED",
            "CHECKPOINT",
        ],
    ) -> EpistemicCommit:
        session = self.runner.session
        now = self.host.now()
        return EpistemicCommit(
            assignment=self.assignment,
            task=session.case.task,
            hypothesis_revisions=dict(session.hypothesis_bindings[self.assignment.assignment_ref]),
            interpretation_revisions={
                row["ref"]: row["revision"] for row in session.epistemic.interpretations()
            },
            epochs=session.epochs,
            freshness_seconds=self.runner.read_coordinator.read_wall_time_seconds,
            context=replace(self.aggregation_context(records, now), findings=()),
            records=records,
            cognition=self.host.cognition(self.assignment),
            goal_analysis=self.host.goal_analysis(self.assignment),
            goal_analysis_history=self.host.goal_analysis_history(self.assignment),
            finding_claims={
                finding.finding_id: claim
                for finding in self.assembly.findings.all()
                if (claim := self.host.claim_for_finding(finding.finding_id)) is not None
            },
            obligations=self.host.obligations(self.assignment),
            knowledge=tuple(
                KnowledgeProjection.capture(item)
                for item in self.verifier_skills.historical_slices()
            ),
            knowledge_deliveries=tuple(self.knowledge_deliveries),
            visible_observation_refs=tuple(row.observation_id for row in self.visible_rows()),
            available_resources={
                key.value: session.budget.available(key) for key in session.budget.limits
            },
            committed_at=now,
            termination=termination,
        )

    def commit(self, report: VerificationReport | None, interruption: str | None) -> None:
        session = self.runner.session
        first_handoff = (
            report is not None and report.agent_reported and not report.interaction_error
            and not _has_completed_verification_handoff(session.trace.events)
        )
        checkpoint = self.capture_checkpoint(
            self.host.assessments(self.assignment),
            "REPORTED" if report else "INTERRUPTED",
        )

        def persist_checkpoint(tx: DomainTransaction) -> None:
            self.persist_verification(tx, checkpoint, report)

        omitted = {"knowledge", "records"} if report else {"knowledge"}
        authority = checkpoint.model_dump(mode="json", exclude=omitted)
        budget_revision = session.budget_revision
        try:
            if report is None:
                session.trace.append(
                    "verification_interrupted",
                    {"assignment_ref": self.assignment.assignment_ref, "goal_id": self.goal.goal_id,
                     "reason_code": interruption, "obligations": [
                         item.model_dump(mode="json")
                         for item in self.host.obligations(self.assignment)
                     ]},
                    commit=persist_checkpoint,
                    authority=authority,
                )
            else:
                session.trace.append(
                    "verification_report", report.model_dump(mode="json"),
                    commit=persist_checkpoint, authority=authority,
                )
        except Exception:
            session.budget_revision = budget_revision
            raise
        session.epistemic_commits.append(checkpoint)
        rows = self.assembly.observations.all_for_case(session.case.case_id)
        reported = set(report.observation_refs if report is not None and report.agent_reported else ())
        has_handoff = False
        for row in (*session.committed_observations, *rows):
            if row.request is None or not (
                row.request.task_ref == self.assignment.assignment_ref or row.observation_id in reported
            ):
                continue
            if self.permits_observation(row) and self.permits_raw(row, "stdout"):
                for raw in row.raw_output_refs:
                    if raw.stream == "stdout" and raw.captured_bytes:
                        session.verification_handoff_windows[row.observation_id, 0, None] = (
                            raw.digest
                        )
                        has_handoff = True
        if self.verifier_access is not None and report is not None and report.agent_reported:
            for assessment in report.accepted_assessments:
                if assessment.assessment_id not in report.reported_assessment_refs:
                    continue
                for ref in assessment.grounding_span_refs:
                    span = self.verifier_access.visible_span(ref)
                    if span is None or span.stream != "stdout":
                        continue
                    prefix = (span.observation_id, 0, None)
                    if prefix not in session.verification_handoff_windows or span.end_byte > MAX_WINDOW_BYTES:
                        session.verification_handoff_windows[
                            span.observation_id, span.start_byte, span.end_byte
                        ] = span.blob_digest
                        has_handoff = True
        if self.verifier_access is not None:
            self.verifier_access.release_working_set()
        if report is None:
            return
        session.completed_reports[self.goal.goal_id] = report
        session.historical_findings.update(
            (finding.finding_id, finding) for finding in self.assembly.findings.all()
        )
        committed_ids = {row.observation_id for row in session.committed_observations}
        session.committed_observations.extend(
            row for row in rows if row.observation_id not in committed_ids
        )
        session.archive_failed |= any(row.raw_archive_status == "FAILED" for row in rows)
        session.network_context = session.network_context.ingest(self.assembly.host.relations)
        pairs: dict[str, tuple[AtomicClaim, VerificationFinding]] = {}
        for ref in report.current_finding_refs:
            claim = self.assembly.host.claim_for_finding(ref)
            finding = self.assembly.findings.get(ref)
            if claim is not None and finding is not None:
                pairs[finding.claim_id] = (claim, finding)
        for claim, finding in pairs.values():

            def applies(claim=claim, finding=finding) -> bool:
                return bool(
                    self.assembly.host.current_findings(
                        self.assembly.assignment, ((claim, finding),)
                    )
                )

            if applies():
                session.current[finding.claim_id] = (claim, finding, applies)
        answered = report.status is GoalResolutionStatus.ANSWERED
        formal_result_key = None
        if answered:
            findings = [
                finding
                for _, finding in session.current_pairs()
                if finding.finding_id in report.finding_refs
            ]
            required = self.assembly.host.required_claim_ids(self.assembly.assignment)
            if (
                required
                and not report.unresolved_conditions
                and required <= {finding.claim_id for finding in findings}
            ):
                reusable = report.model_copy(
                    update={
                        "finding_refs": tuple(finding.finding_id for finding in findings),
                        "current_finding_refs": tuple(finding.finding_id for finding in findings),
                        "evidence_refs": tuple(
                            sorted({ref for finding in findings for ref in finding.evidence_refs})
                        ),
                    }
                )
                self.runner.answered_goals[self.key] = (reusable, session.active_evidence_ids())
                if (
                    self.call.requested_operation is not None
                    and self.addressed
                    and all(
                        self.host.required_claims_address_question(self.assignment, cu.ref)
                        for cu in self.addressed
                    )
                ):
                    formal_result_key = (
                        session.scope.revision,
                        tuple(
                            sorted(
                                stable_claim_id(
                                    session.case.case_id,
                                    session.current[ref][0].model_copy(
                                        update={"polarity": AssertionPolarity.POSITIVE}
                                    ),
                                )
                                for ref in required
                            )
                        ),
                    )
        capability_reasons = tuple(
            sorted({code for code in report.reason_codes if code in CAPABILITY_GAP_CODES})
        )
        if report.agent_assessment is not None:
            session.completed_assessments[self.goal.goal_id] = (self.host, self.assignment)
            outcome = report.investigation.assessment_stop if report.investigation else None
            if self.call.requested_operation is None and report.agent_reported and (
                outcome and outcome.kind != "RESOURCE"
            ):
                # Bind the cache identity to the material visible after this
                # assignment, including evidence the verifier just acquired.
                # Later material changes still produce a different identity.
                completed_context = self.runner.projector.pack()
                evidence = self.call.evidence_refs if self.call.evidence_handoff_requested else tuple(
                    row.evidence_id for row in completed_context.evidence_summary
                    if row.active and row.epoch_match is EpochMatch.MATCH
                )
                spans = tuple(row.span_id for row in completed_context.retained_spans[:8])
                completed_call = self.call.model_copy(update={"evidence_refs": evidence, "span_refs": spans})
                completed_goal = self.goal.model_copy(update={"span_refs": spans})
                completed_key = _goal_key(
                    completed_call, completed_context, completed_goal, self.assignment.cli_capture_commands,
                )
                cached = (
                    report,
                    session.active_evidence_ids(),
                    tuple(row.observation_id for row in session.committed_observations),
                    {
                        resource: session.budget.available(resource)
                        for resource in session.budget.limits
                    },
                )
                self.runner.completed_open_goals[self.key] = cached
                self.runner.completed_open_goals[completed_key] = cached
        material_sources = (
            report.agent_assessment.material_observation_refs if report.agent_assessment else {}
        )
        committed_knowledge: set[tuple[object, ...]] = {
            ("claim", item.claim_id)
            for item in report.obligations
        }
        if report.agent_reported and not report.interaction_error:
            committed_knowledge.update(
                ("goal_critique", self.goal.proposition, row.goal_critique,
                 " ".join(row.statement.split()))
                for row in checkpoint.cognition
                if row.ref in report.cognition_refs and row.goal_critique is not None
                and not row.withdrawn
            )
        hypothesis_refs = tuple(sorted(self.goal.hypothesis_refs))
        for item in report.accepted_assessments:
            if item.assessment_id not in report.current_assessment_refs:
                continue
            basis = {
                self.material_identity(ref, material_sources.get(ref, ref))
                for ref in (*item.grounding_span_refs, *item.proposal.evidence_refs,
                            *item.proposal.finding_refs)
            }
            committed_knowledge.update(
                ("assessment_basis", hypothesis_refs, item.proposal.assessment, ref)
                for ref in basis
            )
        settle = partial(
            self.runner.progress.record_progress, formal_result_key=formal_result_key,
            committed_knowledge=committed_knowledge,
            verification_handoff=first_handoff and _has_completed_verification_handoff(session.trace.events),
            capability_gaps=tuple(
                f"{self.call.requested_operation or 'OPEN_ASSESSMENT'}:{code}"
                for code in capability_reasons
            ),
            outcome=(
                "INVALID_REFERENCE"
                if report.stop_reason == "CLAIMS_REJECTED" and report.reference_issues
                else report.stop_reason
            ),
        )
        if session.access is not None and has_handoff:
            self.runner.progress.verification_settlement = settle
        else:
            settle()
