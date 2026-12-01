"""Case-side authority and persistence for the diagnosis supervisor's tools."""

from json import dumps, loads

from anthill.contracts.case import CaseRecord
from anthill.contracts.context_pack import (
    ContextEpochs,
    ContextPack,
    EpochMatch,
)
from anthill.contracts.enums import (
    CoverageCompleteness,
    EvidenceOrigin,
)
from anthill.contracts.goals import (
    VerificationGoal,
    VerificationGoalProposal,
    VerificationReferenceIssue,
)
from anthill.contracts.scopes import InvestigationScope
from anthill.diagnosis.general_diagnosis.supervisor import (
    DiagnosisTurn,
)
from anthill.diagnosis.hypothesis_verification.tool import (
    VerificationCall,
)
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.network.capabilities import (
    READ_BGP_ROUTE,
    READ_DEVICE_CONFIG,
)


def _bind_verification_goal(
    proposal: VerificationGoalProposal | VerificationGoal,
    *,
    case_id: str,
    diagnosis_revision: int,
    scope_id: str,
    goal_ids: set[str],
) -> VerificationGoal:
    if isinstance(proposal, VerificationGoal):
        return proposal
    index = len(goal_ids) + 1
    goal_id = f"goal:{case_id}:{diagnosis_revision}:{index}"
    while goal_id in goal_ids:
        index += 1
        goal_id = f"goal:{case_id}:{diagnosis_revision}:{index}"
    return proposal.bind(
        goal_id=goal_id,
        case_id=case_id,
        diagnosis_revision=diagnosis_revision,
        requested_scope_ref=scope_id,
        evaluation_context_ref=f"eval:{case_id}",
    )


def _goal_reference_issue(
    goal: VerificationGoal,
    turn: DiagnosisTurn,
    context: ContextPack,
    goal_ids: set[str],
) -> VerificationReferenceIssue | None:
    if not (goal.critical_unknown_refs or goal.hypothesis_refs):
        return VerificationReferenceIssue(
            field="goal.hypothesis_refs",
            code="MISSING_GOAL_REFERENCE",
            invalid_refs=(),
            reference_source=(
                "reference at least one new or committed hypothesis or critical_unknown"
            ),
        )
    active_evidence = {
        item.evidence_id: item.subject_key
        for item in context.evidence_summary
        if item.active and item.epoch_match is EpochMatch.MATCH
    }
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
            "active, epoch-matched context_pack.evidence_summary",
        ),
        (
            "object_refs",
            goal.object_refs,
            set(active_evidence.values()),
            "subject_key in the active, epoch-matched context_pack.evidence_summary",
        ),
        (
            "causal_link_refs",
            goal.causal_link_refs,
            set(),
            "omit causal_link_refs when no causal link registry is supplied",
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
    call: VerificationCall,
    case: CaseRecord,
    scope: InvestigationScope,
    ledger: InMemoryEvidenceLedger,
    epochs: ContextEpochs,
) -> VerificationReferenceIssue | None:
    ref = call.goal.route_input_evidence_ref
    if ref is None:
        return None

    def rejected(code: str, source: str) -> VerificationReferenceIssue:
        return VerificationReferenceIssue(
            field="goal.route_input_evidence_ref", code=code,
            invalid_refs=(ref,), reference_source=source,
        )

    record = next((item for item in ledger.active_for_case(case.case_id)
                   if item.evidence_id == ref), None)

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
        or record is None or record.capability != READ_BGP_ROUTE
        or record.origin is not EvidenceOrigin.OBSERVED_STATE
        or record.coverage.completeness is not CoverageCompleteness.COMPLETE
        or record.fact.get("present") is not True
        or epochs.config_epoch is None or epochs.config_epoch != record.version.config_epoch
        or epochs.state_epoch is None or epochs.state_epoch != record.version.state_epoch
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
        isinstance(domain, list) and len(domain) == expected_len and domain[0] == "BGP_ROUTE"
        and all(isinstance(value, str) for value in domain)
        and domain[4] == expected_table
        and domain[semantics_index] in {"exact_prefix", "covering_prefixes", "longest_prefix_match"}
        and record.subject_key == record.coverage.domain
        and case.task.can_read(domain[1]) and scope.observes(domain[1])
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
    call: VerificationCall,
    candidate_refs: tuple[str, ...],
    delivered_refs: set[str],
    case: CaseRecord,
    scope: InvestigationScope,
    ledger: InMemoryEvidenceLedger,
    epochs: ContextEpochs,
) -> VerificationCall:
    """Bind only a uniquely applicable route already delivered to the proposer."""
    if (
        call.requested_operation != READ_DEVICE_CONFIG
        or not call.targets
        or any(target.prefix is None or target.stage not in {"bgp_import", "bgp_export"}
               for target in call.targets)
        or call.goal.route_input_evidence_ref is not None
    ):
        return call
    matches = []
    for ref in dict.fromkeys(candidate_refs):
        if ref not in delivered_refs:
            continue
        candidate = call.model_copy(update={"goal": call.goal.model_copy(
            update={"route_input_evidence_ref": ref},
        )})
        if _route_input_issue(candidate, case, scope, ledger, epochs) is None:
            matches.append(ref)
    if len(matches) != 1:
        return call
    return call.model_copy(update={"goal": call.goal.model_copy(
        update={"route_input_evidence_ref": matches[0]},
    )})


def _goal_key(call: VerificationCall, context: ContextPack) -> tuple[object, ...]:
    goal = call.goal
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
        tuple(sorted(goal.critical_unknown_refs)),
        tuple(sorted(getattr(goal, "causal_link_refs", ()))),
        tuple(sorted(goal.object_refs)),
        tuple(sorted(goal.finding_refs)),
        tuple(sorted(goal.evidence_refs)),
        tuple(sorted(goal.span_refs)),
        goal.parent_goal_ref,
        goal.assessment_scope,
        goal.causal_scope,
        # A peer selector alone does not express which property the verifier should check.
        goal.question,
    )
