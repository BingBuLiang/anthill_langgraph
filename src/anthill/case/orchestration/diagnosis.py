"""Case-side authority and persistence for the diagnosis supervisor's tools."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from ipaddress import ip_address
from json import dumps, loads
from typing import TYPE_CHECKING

from pydantic import JsonValue, TypeAdapter, ValidationError

from anthill.case.budget import BudgetLedger
from anthill.case.context_pack import aggregate_hypothesis_lineage, build_context_pack
from anthill.case.diagnosis_trace import DiagnosisTrace
from anthill.case.discovery import DiscoveryPass
from anthill.case.orchestration.epistemic_state import EpistemicState
from anthill.case.orchestration.explanation_graph import (
    build_decision_input,
    build_explanation_graph,
    build_reasoning_state,
    reasoning_state_projection,
)
from anthill.case.orchestration.verification_admission import stable_claim_id
from anthill.case.orchestration.verification_host import VerificationHost
from anthill.case.policies.fault_targets import (
    ensure_hypothesis_fault_targets,
    excluded_fault_targets_named,
)
from anthill.case.scoping import revise_scope
from anthill.case.sqlite_store import DomainTransaction
from anthill.contracts.addressing import RoutePrefix
from anthill.contracts.case import CaseRecord, TaskContract
from anthill.contracts.claims import AtomicClaim
from anthill.contracts.commands import CaseRunResult
from anthill.contracts.context import CaseContext
from anthill.contracts.context_pack import (
    ContextEpochs,
    ContextPack,
    ContextPackFocus,
    EpochMatch,
    FindingSummary,
    HypothesisLineage,
)
from anthill.contracts.enums import (
    AssertionPolarity,
    BudgetResource,
    CaseStatus,
    CoverageCompleteness,
    EvidenceOrigin,
    TruthValue,
)
from anthill.contracts.errors import (
    BudgetExceeded,
    ContractViolation,
    PermissionDenied,
    UnsupportedCapability,
)
from anthill.contracts.findings import VerificationFinding
from anthill.contracts.goals import (
    GoalResolutionStatus,
    VerificationGoal,
    VerificationReferenceIssue,
    VerificationReport,
)
from anthill.contracts.scopes import InvestigationScope, InvestigationTarget, ScopeExpansionRequest
from anthill.diagnosis.agents.structured import StructuredModel
from anthill.diagnosis.general_diagnosis.supervisor import (
    DiagnosisTurn,
    GeneralDiagnosisAgent,
    HypothesisAdmissionIssue,
)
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
from anthill.network.capabilities import (
    READ_BGP_PEER,
    READ_BGP_ROUTE,
    READ_DEVICE_CONFIG,
    CapabilityRegistry,
)
from anthill.network.context import NetworkContextView, register_relations
from anthill.verification.predicates import build_first_registry

if TYPE_CHECKING:
    from anthill.case.application import _Assembly

MAX_NO_PROGRESS = 3
TERMINAL_TRUTHS = frozenset({TruthValue.TRUE, TruthValue.FALSE})
_ROUTE_PREFIX = TypeAdapter(RoutePrefix)
_BGP_VERIFICATION_SELECTORS = {
    READ_BGP_ROUTE: ("vrf", "afi_safi", "table", "prefix"),
    READ_BGP_PEER: ("vrf", "afi_safi", "peer"),
}
VERIFICATION_OPERATIONS = frozenset(
    operation for spec in build_first_registry().specifications
    for operation in spec.acquisition_operations
)
CAPABILITY_GAP_CODES = frozenset(
    {
        "CAPABILITY_UNAVAILABLE",
        "CHECKER_UNAVAILABLE",
        "REQUIREMENT_RULE_UNAVAILABLE",
        "UNSUPPORTED_SEMANTICS",
    }
)


@dataclass(frozen=True)
class _AdmissionVerdict:
    r"""L4 假设准入的拒绝裁决：`feedback` 是模型下一轮可见的反馈。

    - 普通准入错误：`feedback` 保持原有字符串格式（兼容历史契约）；
    - 归因约束（`EXCLUDED_FAULT_TARGET`）：`feedback` 是结构化的
      `HypothesisAdmissionIssue`，并额外携带被拒对象与约束，供
      `DiagnosisTrace` 完整落盘。
    """

    reason: str
    feedback: JsonValue
    rejected_hypothesis_refs: tuple[str, ...] = ()
    rejected_fault_targets: tuple[str, ...] = ()
    constraints: tuple[str, ...] = ()


def _review_turn(
    turn: DiagnosisTurn,
    *,
    context: ContextPack,
    task: TaskContract,
    known_hypotheses: set[str],
    revision: int,
    required_stop: str | None,
    hypothesis_lineage: tuple[HypothesisLineage, ...] = (),
    previous_hypothesis_state: Mapping[str, tuple[str, tuple[str, ...]]] | None = None,
) -> _AdmissionVerdict | None:
    if turn.verify_hypothesis and turn.verify_hypothesis.goal.diagnosis_revision != revision:
        return _AdmissionVerdict(
            reason="DIAGNOSIS_REVISION_MISMATCH", feedback="DIAGNOSIS_REVISION_MISMATCH"
        )
    if required_stop is not None and turn.abstain is None:
        reason = f"{required_stop}: the final turn must abstain"
        return _AdmissionVerdict(reason=reason, feedback=reason)

    # L4 归因硬闸门（P0-1）：$E$ 设备不能成为根因归因目标，但仍可作证据来源。
    # 这里刻意只校验 `fault_targets`，不校验 `finding_refs`：被排除设备上的证据、
    # 依赖与传播节点依旧合法（读 ≠ 归因）。`ensure_hypothesis_fault_targets` 是
    # 唯一判定入口，本函数把其 PermissionDenied 转成结构化、可解释、可修复的反馈。
    excluded_by_ref: dict[str, tuple[str, ...]] = {}
    for hypothesis in turn.hypotheses:
        try:
            ensure_hypothesis_fault_targets(
                task, hypothesis.fault_targets, hypothesis_id=hypothesis.ref
            )
        except PermissionDenied:
            excluded_by_ref[hypothesis.ref] = tuple(
                sorted(excluded_fault_targets_named(task, hypothesis.fault_targets))
            )
    if excluded_by_ref:
        refs = tuple(sorted(excluded_by_ref))
        targets = {
            target
            for values in excluded_by_ref.values()
            for target in values
        }
        targets = tuple(sorted(targets))
        constraints = tuple(sorted(task.excluded_fault_targets))
        issue = HypothesisAdmissionIssue(
            code="EXCLUDED_FAULT_TARGET",
            rejected_hypothesis_refs=refs,
            rejected_fault_targets=targets,
            constraints=constraints,
            reason=(
                "EXCLUDED_FAULT_TARGET: an excluded device may be used as an evidence "
                "source, propagation node, or dependency, but may not be named as the "
                "candidate root cause fault target. Re-propose these hypotheses with "
                "fault_targets restricted to non-excluded devices, or without naming the "
                f"excluded device(s): {', '.join(targets)}."
            ),
        )
        return _AdmissionVerdict(
            reason="EXCLUDED_FAULT_TARGET",
            feedback=issue.model_dump(mode="json"),
            rejected_hypothesis_refs=refs,
            rejected_fault_targets=targets,
            constraints=constraints,
        )

    available = {
        item.finding.finding_id: item.finding.assertion_truth
        for item in context.finding_summary
        if item.epoch_match is EpochMatch.MATCH and not item.unavailable_evidence_refs
    }
    terminal = {ref for ref, truth in available.items() if truth in TERMINAL_TRUTHS}
    for index, hypothesis in enumerate(turn.hypotheses):
        refs = set(hypothesis.finding_refs)
        if not refs <= available.keys():
            reason = "INVALID_FINDING_REFS: use current Finding IDs from ContextPack"
            return _AdmissionVerdict(reason=reason, feedback=reason)
        if hypothesis.assessment == "PROPOSED":
            continue
        if hypothesis.ref not in known_hypotheses:
            reason = f"UNKNOWN_HYPOTHESIS_REF: {hypothesis.ref}; use PROPOSED for new refs"
            return _AdmissionVerdict(reason=reason, feedback={
                "code": "UNKNOWN_HYPOTHESIS_REF",
                "field_path": f"hypotheses[{index}].assessment",
                "constraint": "NEW_HYPOTHESIS_REQUIRES_PROPOSED",
                "hypothesis_ref": hypothesis.ref,
                "committed": False,
                "value": hypothesis.assessment,
                "allowed_assessments": ["PROPOSED"],
                "reason": reason,
            })
        if hypothesis.assessment != "RETAINED" and (not refs or not refs <= terminal):
            reason = "NON_TERMINAL_FINDING_REFS: cite current TRUE or FALSE Findings"
            return _AdmissionVerdict(reason=reason, feedback=reason)

    # L4-P2 最小解释结构闸门（§5.2/5.4，gap 对照分析 §10.1“最小档”）。
    # 宿主只核稿**结构自洽**与**引用完整性**，绝不把模型的自评当真值来源：
    # 支持关系必须落在已引用 Findings 内；冲突必须落在当前可用 Findings 内；
    # 声明决定性反证（CONTRADICTED）必须至少点名一条冲突 Finding，否则
    # “被反驳”就是无证据托底的自述（INV-13 / 无 LLM 注入检查结论）。
    for index, hypothesis in enumerate(turn.hypotheses):
        if not set(hypothesis.supported_findings) <= set(hypothesis.finding_refs):
            reason = (
                "INVALID_SUPPORTED_FINDINGS: supported_findings must be a subset "
                "of finding_refs (SUPPORTS §5.2); cite the supporting Findings first."
            )
            return _AdmissionVerdict(reason=reason, feedback={
                "code": "INVALID_SUPPORTED_FINDINGS",
                "field_path": f"hypotheses[{index}].supported_findings",
                "hypothesis_ref": hypothesis.ref,
                "supported_findings": sorted(hypothesis.supported_findings),
                "finding_refs": sorted(hypothesis.finding_refs),
                "committed": False,
                "reason": reason,
            })
        if hypothesis.conflicting_findings and not (
            set(hypothesis.conflicting_findings) <= available.keys()
        ):
            reason = (
                "INVALID_CONFLICTING_FINDINGS: conflicting_findings must cite current "
                "Finding IDs from ContextPack"
            )
            return _AdmissionVerdict(reason=reason, feedback={
                "code": "INVALID_CONFLICTING_FINDINGS",
                "field_path": f"hypotheses[{index}].conflicting_findings",
                "hypothesis_ref": hypothesis.ref,
                "conflicting_findings": sorted(hypothesis.conflicting_findings),
                "available_finding_ids": sorted(available),
                "committed": False,
                "reason": reason,
            })
        if hypothesis.explanation_status == "CONTRADICTED" and not hypothesis.conflicting_findings:
            reason = (
                "UNGROUNDED_CONTRADICTION: explanation_status=CONTRADICTED requires at "
                "least one conflicting_finding naming the counter-evidence (X dimension §5.4)"
            )
            return _AdmissionVerdict(reason=reason, feedback={
                "code": "UNGROUNDED_CONTRADICTION",
                "field_path": f"hypotheses[{index}].explanation_status",
                "hypothesis_ref": hypothesis.ref,
                "committed": False,
                "reason": reason,
            })

    # L4-P2 档位变更的“新证纪律”闸门：一条**已存在**假设（ref ∈ known_hypotheses，
    # 即此前已被受理）要改档为 WEAKENED/STRENGTHENED/SUPPORTED 时，必须引用至少
    # 一条**本轮新增**的终结 Finding（相对上一快照），否则“改档”就是只凭旧证据
    # 空转——manual8 运行里“无新反证却把 H4 降档为 WEAKENED”正是这个空转形态。
    # 未提供上一快照（previous_hypothesis_state=None）时静默放行，与
    # hypothesis_lineage 缺省空元组时静默放行的既有语义一致。
    if previous_hypothesis_state:
        for index, hypothesis in enumerate(turn.hypotheses):
            previous = previous_hypothesis_state.get(hypothesis.ref)
            if previous is None or previous[0] == hypothesis.assessment:
                continue
            if hypothesis.assessment not in {"WEAKENED", "STRENGTHENED", "SUPPORTED"}:
                continue
            fresh = set(hypothesis.finding_refs) - set(previous[1])
            if fresh:
                continue
            reason = (
                "ASSESSMENT_WITHOUT_FRESH_EVIDENCE: hypothesis "
                f"{hypothesis.ref} is changing assessment {previous[0]} -> "
                f"{hypothesis.assessment} but cites no new Finding "
                "relative to its last approved revision. Any change of assessment "
                "must be grounded in fresh decision-relevant Findings; keep the "
                "prior assessment if no new evidence arrived, or cite the new "
                "terminal Finding that drives the change."
            )
            return _AdmissionVerdict(reason=reason, feedback={
                "code": "ASSESSMENT_WITHOUT_FRESH_EVIDENCE",
                "field_path": f"hypotheses[{index}].assessment",
                "hypothesis_ref": hypothesis.ref,
                "previous_assessment": previous[0],
                "assessment": hypothesis.assessment,
                "previous_finding_refs": sorted(previous[1]),
                "finding_refs": sorted(hypothesis.finding_refs),
                "committed": False,
                "reason": reason,
            })

    # Phase 2 假设级谱系闸门（确定性消费 `hypothesis_lineage`）：
    # 同一底层物理采样派生出的多条证据被当作“多次独立交叉印证”，正是 INV-10 要防的
    # 过度加权。当一条假设引用 >=2 条 Finding、且这些 Finding 依托的证据全部回溯到
    # **同一次物理采样**（`source_observation_count == 1` 且存在 >=2 条证据）时，
    # 拒绝该“独立性表述”。这里**绝不要求补采**（单一充分源即可维持该假设——
    # Phase 2 不变式 4）：修复方式是改述（只明确引用那一条源、或去掉“独立印证”的
    # 措辞），而不是加大读取。未提供谱系投影时闸门静默放行（缺省默认空元组）。
    lineage_by_ref = {item.hypothesis_ref: item.lineage for item in hypothesis_lineage}
    for hypothesis in turn.hypotheses:
        refs = set(hypothesis.finding_refs)
        if len(refs) < 2:
            continue
        lineage = lineage_by_ref.get(hypothesis.ref)
        if lineage is None or lineage.evidence_count < 2 or lineage.source_observation_count != 1:
            continue
        shared = lineage.known_shared_sources
        shared_evidence_ids = sorted(
            evidence_id for group in shared for evidence_id in group.evidence_ids
        )
        shared_note = (
            ", ".join(shared_evidence_ids) if shared_evidence_ids else "one observation"
        )
        issue = HypothesisAdmissionIssue(
            code="NON_INDEPENDENT_SOURCE",
            rejected_hypothesis_refs=(hypothesis.ref,),
            constraints=(hypothesis.ref,),
            reason=(
                "NON_INDEPENDENT_SOURCE: the findings cited together all derive from a "
                "single physical observation; treating them as independent corroboration "
                "would double-count one sampling (INV-10). No re-acquisition is required: "
                "re-propose this hypothesis citing only the single underlying source "
                f"explicitly. Shared source evidence: {shared_note}."
            ),
        )
        return _AdmissionVerdict(
            reason="NON_INDEPENDENT_SOURCE",
            feedback=issue.model_dump(mode="json"),
            rejected_hypothesis_refs=(hypothesis.ref,),
        )
    return None


def _goal_reference_issue(
    goal: VerificationGoal, turn: DiagnosisTurn, context: ContextPack, goal_ids: set[str]
) -> VerificationReferenceIssue | None:
    if not goal.critical_unknown_refs:
        return VerificationReferenceIssue(
            field="goal.critical_unknown_refs",
            code="MISSING_GOAL_REFERENCE",
            invalid_refs=(),
            reference_source="reference at least one critical_unknown in the Host-approved turn",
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
            {item.ref for item in turn.hypotheses},
            "hypotheses in the Host-approved turn",
        ),
        (
            "critical_unknown_refs",
            goal.critical_unknown_refs,
            {item.ref for item in turn.critical_unknowns},
            "critical_unknowns in the approved turn",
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
        isinstance(domain, list) and len(domain) == 7 and domain[0] == "BGP_ROUTE"
        and all(isinstance(value, str) for value in domain)
        and domain[4] == "loc_rib"
        and domain[6] in {"exact_prefix", "covering_prefixes", "longest_prefix_match"}
        and record.subject_key == record.coverage.domain
        and case.task.can_read(domain[1]) and scope.observes(domain[1])
    ):
        return rejected("ROUTE_INPUT_SCOPE_MISMATCH", "Use an authorized Loc-RIB evidence scope.")
    prefixes = record.fact.get("observed_prefixes")
    if not isinstance(prefixes, list) or len(prefixes) != 1 or not isinstance(prefixes[0], str):
        return rejected(
            "ROUTE_INPUT_UNRESOLVED",
            "Select evidence for one actual NLRI. If multiple routes cover the address, "
            "observe the relevant route separately before evaluating its policy.",
        )
    targets = tuple(target for target in call.targets if target.prefix is not None)
    if not targets or any(
        (target.vrf, target.afi_safi, target.prefix) != (domain[2], domain[3], prefixes[0])
        or target.stage not in {"bgp_import", "bgp_export"}
        for target in targets
    ):
        return rejected(
            "ROUTE_INPUT_TARGET_MISMATCH",
            "Use the observed NLRI verbatim as the policy target prefix, in the same VRF and AFI.",
        )
    return None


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
        tuple(sorted(goal.causal_link_refs)),
        tuple(sorted(goal.object_refs)),
        tuple(sorted(goal.finding_refs)),
        tuple(sorted(goal.evidence_refs)),
        goal.parent_goal_ref,
        # A peer selector alone does not express which property the verifier should check.
        goal.question,
    )


def _approved_turn_detail_evidence_ids(
    approved_turn: DiagnosisTurn | None,
    pairs: tuple[tuple[AtomicClaim, VerificationFinding], ...],
) -> tuple[str, ...]:
    """P0-2 按需明细的宿主侧来源：上一轮已受理假设**声明引用**的证据。

    agent 没有输出 evidence-id 的专有字段，但 `Hypothesis.finding_refs` 是它
    承诺“假设由哪些 Finding 支撑”的唯一表面。Host 把这些 finding 经
    `finding.evidence_refs` 映射回**已入库**证据，交给下一轮 Pack 投影完整明细
    （不裁剪 entries / policy_sequences）。这是宿主决定、只读 ledger、绝不触发
    网络读取；agent 不需要新增输出字段或工具，也不注入任何检查结论。

    纯函数、参数显式，便于单测钉住裁剪与映射规则。返回空元组表示没有已受理
    假设或没有任何声明 finding 有已入库证据可投影。
    """
    if approved_turn is None:
        return ()
    by_finding = {finding.finding_id: finding for _, finding in pairs}
    declared = {
        evidence_ref
        for hypothesis in approved_turn.hypotheses
        for finding_ref in hypothesis.finding_refs
        if finding_ref in by_finding
        for evidence_ref in by_finding[finding_ref].evidence_refs
    }
    return tuple(sorted(declared))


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
    budget = BudgetLedger({**quotas, BudgetResource.SCOPE_PIVOT: 2})
    store = trace.store
    budget_revision = 0
    current: dict[str, tuple[AtomicClaim, VerificationFinding, Callable[[], bool]]] = {}
    known_hypotheses: set[str] = set()
    goal_ids: set[str] = set()
    assignment_hosts: list[VerificationHost] = []
    answered_goals: dict[tuple[object, ...], tuple[VerificationReport, frozenset[str]]] = {}
    approved_turn: DiagnosisTurn | None = None
    known_results: set[tuple[str, TruthValue]] = set()
    known_gaps: set[tuple[int, str]] = set()
    known_resolved: set[tuple[object, ...]] = set()
    # L4-P1 持久认识状态：假设/关键未知的跨轮生命周期（宿主侧确定性投影）。
    epistemic = EpistemicState(case_id=case.case_id)
    no_progress = 0
    installed_verification_operations = VERIFICATION_OPERATIONS & capabilities.operations
    verification_operations = (
        installed_verification_operations & case.task.allowed_operations
    ) - case.task.denied_operations
    if store is not None:
        with store.transaction() as tx:
            tx.create_budget(case.case_id, "VERIFICATION", budget)

    def persist_budget(tx: DomainTransaction) -> None:
        nonlocal budget_revision
        tx.replace_budget(case.case_id, "VERIFICATION", budget, expected_revision=budget_revision)
        budget_revision, _ = tx.budget(case.case_id, "VERIFICATION")

    def current_pairs() -> tuple[tuple[AtomicClaim, VerificationFinding], ...]:
        revised: list[JsonValue] = [
            item.model_dump(mode="json")
            for host in assignment_hosts for item in host.refresh_obligations()
        ]
        if revised:
            trace.append("verification_obligations_revised", {"obligations": revised})
        return tuple((claim, finding) for claim, finding, applies in current.values() if applies())

    def pack() -> ContextPack:
        pairs = current_pairs()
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
            findings=pairs,
            discovery=(
                discovery if discovery is not None and discovery.scope == scope
                and discovery.context == case_context and discovery.network_view == network_context
                else None
            ),
            # Phase 2：把当前已受理假设的 E-C-H 引用交给打包器，投影出**假设级**
            # 谱系去重视图（仅描述支撑来源的物理采样次数，不删除同源事实、不生成
            # 读取计划）。只有存在已受理假设时才投影，否则为空元组。
            hypotheses=(
                {hypothesis.ref: hypothesis.finding_refs for hypothesis in approved_turn.hypotheses}
                if approved_turn is not None
                else None
            ),
            # P0-2 按需明细：agent 已承诺的 finding 证据在下一轮 Pack 里完整投影
            # （不裁剪 entries / policy_sequences）。只看已入库 ledger，不触发读取。
            focus=ContextPackFocus(
                evidence_detail_ids=_approved_turn_detail_evidence_ids(approved_turn, pairs)
            ),
        )
        return result.model_copy(
            update={
                "finding_summary": tuple(
                    item
                    for item in result.finding_summary
                    if item.epoch_match is EpochMatch.MATCH and not item.unavailable_evidence_refs
                ),
                # L4-P1：持久认识状态随 Pack 投影，Agent 能看到跨轮假设/未知历史，
                # 不需要靠自己的 memory 重建“这条未知之前是否已解决”。
                "epistemic_state": epistemic.summary(),
            }
        )

    def review_turn(
        turn: DiagnosisTurn, revision: int, required_stop: str | None
    ) -> JsonValue | None:
        nonlocal approved_turn
        context = pack()
        # Phase 2：把**当前轮**假设的 E-C-H 引用在带完整 Ledger 的准入侧聚合，
        # 供 `_review_turn` 做确定性消费（非独立性校验）。这与打包器对
        # `approved_turn` 的投影互补：打包器投影的是上一轮已受理假设，这里
        # 消费的是正在被审查的这一轮。
        current_lineage: tuple[HypothesisLineage, ...] = ()
        if any(hypothesis.finding_refs for hypothesis in turn.hypotheses):
            current_lineage = aggregate_hypothesis_lineage(
                {hypothesis.ref: hypothesis.finding_refs for hypothesis in turn.hypotheses},
                tuple(
                    FindingSummary(
                        claim=claim,
                        finding=finding,
                        epoch_match=EpochMatch.MATCH,
                    )
                    for claim, finding in current_pairs()
                ),
                tuple(ledger.active_for_case(case.case_id)),
            )
        verdict = _review_turn(
            turn,
            context=context,
            task=case.task,
            known_hypotheses=known_hypotheses,
            revision=revision,
            required_stop=required_stop,
            hypothesis_lineage=current_lineage,
            # L4-P2：上一张“已受理”快照 = 唯一判定“改档是否带新证据”的参照系。
            previous_hypothesis_state={
                hypothesis.ref: (
                    hypothesis.assessment,
                    hypothesis.finding_refs,
                )
                for hypothesis in epistemic.summary().hypotheses
            },
        )
        payload = turn.model_dump(mode="json")
        payload.update(
            diagnosis_revision=revision, scope_revision=context.investigation_scope.revision
        )
        if verdict is not None:
            if verdict.rejected_fault_targets or verdict.constraints:
                payload["rejected_hypothesis_refs"] = list(verdict.rejected_hypothesis_refs)
                payload["rejected_fault_targets"] = list(verdict.rejected_fault_targets)
                payload["constraints"] = list(verdict.constraints)
            if isinstance(verdict.feedback, dict):
                payload["admission_issue"] = verdict.feedback
            payload["reason"] = verdict.reason
            trace.append("diagnosis_turn_rejected", payload)
            return verdict.feedback
        trace.append("diagnosis_turn", payload)
        known_hypotheses.update(hypothesis.ref for hypothesis in turn.hypotheses)
        approved_turn = turn
        # L4-P1：受理即写入持久认识状态（假设快照 + 关键未知生命周期）。
        epistemic.record_turn(turn, revision=revision)
        return None

    def active_evidence_ids() -> frozenset[str]:
        return frozenset(item.evidence_id for item in ledger.active_for_case(case.case_id))

    def trusted_context(context: ContextPack) -> set[tuple[str, str]]:
        return {
            ("object", item.subject_key)
            for item in context.evidence_summary
            if item.active and item.epoch_match is EpochMatch.MATCH
        } | {
            ("relation", item.relation.relation_id)
            for item in context.network_context.relevant_relations
            if item.epoch_match is EpochMatch.MATCH
        }

    known_context = trusted_context(pack())
    cited_findings: set[str] = set()

    def record_progress(
        *,
        scope_changed: bool = False,
        capability_gaps: tuple[str, ...] = (),
        resolved_goal: tuple[object, ...] | None = None,
        outcome: str = "SCOPE_REVIEW",
        turn: DiagnosisTurn | None = None,
    ) -> None:
        nonlocal no_progress
        context = pack()
        turn = turn or approved_turn
        results = {
            (
                stable_claim_id(
                    case.case_id,
                    item.claim.model_copy(update={"polarity": AssertionPolarity.POSITIVE}),
                ),
                item.finding.predicate_truth,
            )
            for item in context.finding_summary
            if item.finding.predicate_truth is not TruthValue.UNKNOWN
        }
        trusted = trusted_context(context)
        gaps = {(scope.revision, gap) for gap in capability_gaps}
        visible = {item.finding.finding_id for item in context.finding_summary}
        cited = {ref for h in turn.hypotheses for ref in h.finding_refs} if turn else set()
        changes: list[JsonValue] = [
            code
            for code, changed in (
                ("SCOPE_CHANGED", scope_changed),
                ("NEW_FINDING_RESULT", bool(results - known_results)),
                ("NEW_TRUSTED_CONTEXT", bool(trusted - known_context)),
                ("SUPPORT_UNAVAILABLE", bool(cited - visible - cited_findings)),
                (
                    "CRITICAL_UNKNOWN_RESOLVED",
                    resolved_goal is not None and resolved_goal not in known_resolved,
                ),
                ("NEW_CAPABILITY_GAP", bool(gaps - known_gaps)),
            )
            if changed
        ]
        if outcome != "INVALID_REFERENCE":
            no_progress = 0 if changes else no_progress + 1
        known_results.update(results)
        known_context.update(trusted)
        cited_findings.update(cited - visible)
        if resolved_goal is not None:
            known_resolved.add(resolved_goal)
        known_gaps.update(gaps)
        trace.append(
            "diagnosis_progress",
            {"outcome": outcome, "changes": changes, "consecutive_no_progress": no_progress},
        )

    async def review_scope(request: ScopeExpansionRequest) -> str:
        nonlocal scope
        lease = f"scope:{request.request_id}"
        quota = {BudgetResource.SCOPE_PIVOT: 1}
        try:
            if set(request.supporting_evidence_refs) - active_evidence_ids():
                raise ContractViolation("INVALID_SCOPE_EVIDENCE_REFS")
            candidate = revise_scope(scope, request, task=case.task)
            if candidate == scope:
                record_progress()
                return "SCOPE_UNCHANGED"
            budget.reserve(lease, quota)
            budget.commit(lease, quota)
        except (BudgetExceeded, ContractViolation, PermissionDenied) as exc:
            trace.append("scope_review", {"request_id": request.request_id, "reason": str(exc)})
            record_progress()
            return str(exc)

        def persist_scope(tx: DomainTransaction) -> None:
            tx.replace_scope(candidate, expected_revision=scope.revision)
            persist_budget(tx)

        trace.append("scope_revised", candidate.model_dump(mode="json"), commit=persist_scope)
        scope = candidate
        for host in assignment_hosts:
            revised = host.revise_scope(scope)
            if revised:
                trace.append("verification_obligations_revised", {
                    "scope_ref": scope.scope_id, "scope_revision": scope.revision,
                    "obligations": [item.model_dump(mode="json") for item in revised],
                })
        assignment_hosts.clear()
        current.clear()
        record_progress(scope_changed=True)
        return f"SCOPE_REVISED: {scope.scope_id} revision {scope.revision}"

    def authorize(call: VerificationCall) -> VerificationWork | VerificationReport:
        nonlocal approved_turn
        goal = call.goal
        turn, approved_turn = approved_turn, None
        if turn is None or turn.verify_hypothesis != call:
            raise ContractViolation("VERIFICATION_TURN_NOT_COMMITTED")
        context = pack()

        def blocked(
            stop: str,
            reason: str,
            issue: VerificationReferenceIssue | None = None,
        ) -> VerificationReport:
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
                unresolved_conditions=(reason,),
                unresolved_unknown_refs=goal.critical_unknown_refs,
                reference_issues=(issue,) if issue else (),
            )
            trace.record("verification_report", report)
            record_progress(
                capability_gaps=(call.requested_operation,) if stop == "UNSUPPORTED" else (),
                outcome=stop,
                turn=turn,
            )
            return report

        issue = _goal_reference_issue(goal, turn, context, goal_ids)
        if issue is not None:
            return blocked("INVALID_REFERENCE", f"Invalid reference in {issue.field}", issue)
        addressed = tuple(
            item for item in turn.critical_unknowns if item.ref in goal.critical_unknown_refs
        )
        mismatched = tuple(
            item.ref
            for item in addressed
            if item.observation_operation not in {None, call.requested_operation}
        )
        if mismatched:
            return blocked(
                "INVALID_REFERENCE",
                "Requested operation cannot address the declared observable",
                VerificationReferenceIssue(
                    field="goal.critical_unknown_refs",
                    code="OBSERVATION_OPERATION_MISMATCH",
                    invalid_refs=mismatched,
                    reference_source="match critical_unknowns[].observation_operation to "
                    "verify_hypothesis.requested_operation or propose a separate observable",
                ),
            )
        if goal.goal_id in goal_ids:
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
            if call.requested_operation not in installed_verification_operations:
                raise UnsupportedCapability(
                    f"No end-to-end checker and read path for {call.requested_operation}"
                )
            if call.requested_operation not in verification_operations:
                raise PermissionDenied(f"READ_NOT_AUTHORIZED: {call.requested_operation}")
            route_issue = _route_input_issue(call, case, scope, ledger, epochs)
            if route_issue is not None:
                return blocked("INVALID_REFERENCE", route_issue.reference_source, route_issue)
            for target in call.targets:
                if not case.task.can_read(target.device):
                    raise PermissionDenied(f"READ_NOT_AUTHORIZED: {target.device}")
                if scope.ready and not scope.admits(target):
                    raise ContractViolation(
                        f"OUTSIDE_INVESTIGATION_SCOPE: {target.device}; use revise_scope "
                        "with a task-related rationale and the current scope revision"
                    )
                required = _BGP_VERIFICATION_SELECTORS.get(call.requested_operation, ())
                if missing := [field for field in required if not getattr(target, field)]:
                    raise ContractViolation(
                        f"INCOMPLETE_VERIFICATION_TARGET: {target.device} needs "
                        f"{', '.join(missing)} for {call.requested_operation}"
                    )
                if call.requested_operation == READ_BGP_ROUTE:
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
            key = _goal_key(call, context)
            if previous := answered_goals.get(key):
                report, evidence_ids = previous
                visible = {item.finding.finding_id for item in context.finding_summary}
                if evidence_ids == active_evidence_ids() and visible.issuperset(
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
                            "read_statuses": (),
                            "read_coverages": (),
                            "reference_issues": (),
                            "decision_impact": goal.expected_decision_impact,
                        }
                    )
                    goal_ids.add(goal.goal_id)
                    trace.record("verification_report", reused)
                    record_progress(outcome="REUSED_RESULT", turn=turn)
                    return reused
            assembly = assemble(scope, goal, call.targets, budget, call.requested_operation)
        except UnsupportedCapability as exc:
            return blocked("UNSUPPORTED", str(exc))
        except BudgetExceeded as exc:
            return blocked("BUDGET_EXCEEDED", str(exc))
        except (ContractViolation, PermissionDenied) as exc:
            return blocked("ASSIGNMENT_REJECTED", str(exc))
        trace.append(
            "verification_assignment",
            assembly.assignment.model_dump(mode="json"),
            commit=persist_budget,
        )
        goal_ids.add(goal.goal_id)
        assignment_hosts.append(assembly.host)
        planner = ModelVerificationPlanner(
            model,
            assembly.assignment,
            assembly.host.runtime,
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

        def persist_verification(tx: DomainTransaction) -> None:
            persist_material(tx, case.case_id, assembly.observations, ledger)
            persist_budget(tx)
            tx.register_relations(
                case.case_id, assembly.host.relations,
                expected_revision=tx.network_view(case.case_id).revision,
            )
            for finding in assembly.findings.all():
                tx.append_finding(case.case_id, finding)

        def commit(report: VerificationReport | None) -> None:
            nonlocal network_context
            if report is None:
                trace.append(
                    "verification_interrupted",
                    {
                        "assignment_ref": assembly.assignment.assignment_ref,
                        "obligations": [
                            item.model_dump(mode="json")
                            for item in assembly.host.obligations(assembly.assignment)
                        ],
                    },
                    commit=persist_verification,
                )
                return
            trace.append(
                "verification_report", report.model_dump(mode="json"), commit=persist_verification
            )
            network_context = register_relations(network_context, assembly.host.relations).view
            pairs: dict[str, tuple[AtomicClaim, VerificationFinding]] = {}
            for ref in report.current_finding_refs:
                claim = assembly.host.claim_for_finding(ref)
                finding = assembly.findings.get(ref)
                if claim is not None and finding is not None:
                    pairs[finding.claim_id] = (claim, finding)
            for claim, finding in pairs.values():
                def applies(claim=claim, finding=finding) -> bool:
                    return bool(assembly.host.current_findings(
                        assembly.assignment, ((claim, finding),)
                    ))

                if applies():
                    current[finding.claim_id] = (claim, finding, applies)
            answered = report.status is GoalResolutionStatus.ANSWERED
            resolved_goal = None
            if answered:
                findings = [
                    finding
                    for _, finding in current_pairs()
                    if finding.finding_id in report.finding_refs
                ]
                required = assembly.host.required_claim_ids(assembly.assignment)
                if (
                    required
                    and not report.unresolved_conditions
                    and required <= {finding.claim_id for finding in findings}
                ):
                    reusable = report.model_copy(
                        update={
                            "finding_refs": tuple(finding.finding_id for finding in findings),
                            "current_finding_refs": tuple(
                                finding.finding_id for finding in findings
                            ),
                            "evidence_refs": tuple(
                                sorted(
                                    {ref for finding in findings for ref in finding.evidence_refs}
                                )
                            ),
                        }
                    )
                    answered_goals[key] = (reusable, active_evidence_ids())
                    if all(
                        item.observation_operation == call.requested_operation for item in addressed
                    ):
                        resolved_goal = (
                            scope.revision,
                            tuple(
                                sorted(
                                    stable_claim_id(
                                        case.case_id,
                                        current[ref][0].model_copy(
                                            update={"polarity": AssertionPolarity.POSITIVE}
                                        ),
                                    )
                                    for ref in required
                                )
                            ),
                        )
            if resolved_goal is not None and call.goal.critical_unknown_refs:
                # L4-P1：一条 Goal 被决定性回答 → 该 Goal 引用的关键未知判为
                # RESOLVED，并记录支撑 Finding（随后若被重新声明则回到 OPEN）。
                epistemic.record_resolution(
                    cu_refs=call.goal.critical_unknown_refs,
                    finding_refs=(
                        finding.finding_id
                        for _, finding in current_pairs()
                        if finding.finding_id in report.finding_refs
                    ),
                    revision=call.goal.diagnosis_revision,
                )
            record_progress(
                resolved_goal=resolved_goal,
                capability_gaps=tuple(
                    f"{call.requested_operation}:{code}"
                    for code in report.reason_codes
                    if code in CAPABILITY_GAP_CODES
                ),
                outcome=(
                    "INVALID_REFERENCE"
                    if report.stop_reason == "CLAIMS_REJECTED" and report.reference_issues
                    else report.stop_reason
                ),
                turn=turn,
            )

        return VerificationWork(assembly.assignment, worker, commit)

    def required_stop() -> str | None:
        if budget.available(BudgetResource.VERIFY_STEP) == 0:
            return "VERIFICATION_BUDGET_EXHAUSTED"
        return "NO_PROGRESS" if no_progress >= MAX_NO_PROGRESS else None

    admission_state: dict[str, JsonValue] = {"consecutive_rejections": 0}

    def record_correction(payload: dict[str, JsonValue]) -> None:
        admission_state.update(payload)
        trace.append("diagnosis_correction", payload)

    stop = await GeneralDiagnosisAgent(model).run(
        context_pack=pack,
        verify_hypothesis=VerifyHypothesisTool(authorize),
        revise_scope=review_scope,
        review_turn=review_turn,
        required_stop=required_stop,
        verification_operations=verification_operations,
        committed_hypothesis_refs=lambda: sorted(known_hypotheses),
        record_correction=record_correction,
    )

    def persist_stop(tx: DomainTransaction) -> None:
        persist_material(tx, case.case_id, InMemoryObservationStore(), ledger)
        tx.replace(
            case.model_copy(update={"status": CaseStatus.ABSTAINED, "revision": case.revision + 1}),
            expected_revision=case.revision,
        )

    # L4-P3：在收口审计前，用**当前权威状态**生成 E–C–H 投影与 L5 输入准备。
    # 全部来自已受理 turn / 已提交 report / ledger，确定性，无模型自述注入。
    _final_pack = pack()
    _final_epistemic = epistemic.summary()
    _epochs_version = f"{epochs.config_epoch}@{epochs.state_epoch}"
    _available_findings = {
        item.finding.finding_id: item.finding.assertion_truth.value
        for item in _final_pack.finding_summary
        if item.epoch_match is EpochMatch.MATCH and not item.unavailable_evidence_refs
    }
    _hypotheses_json = [h.model_dump(mode="json") for h in _final_epistemic.hypotheses]
    _unknowns_json = [u.model_dump(mode="json") for u in _final_epistemic.critical_unknowns]
    _explanation_graph = build_explanation_graph(
        case_id=case.case_id,
        revision=scope.revision,
        evidence_version=_epochs_version,
        hypotheses=_hypotheses_json,
        critical_unknowns=_unknowns_json,
        findings=[
            {
                "finding_id": item.finding.finding_id,
                "assertion_truth": item.finding.assertion_truth.value,
                "evidence_refs": list(item.finding.evidence_refs),
            }
            for item in _final_pack.finding_summary
            if item.epoch_match is EpochMatch.MATCH
        ],
        evidence=[
            record.model_dump(mode="json") for record in ledger.active_for_case(case.case_id)
        ],
    )
    _l5_input = build_decision_input(
        case_id=case.case_id,
        scope_revision=scope.revision,
        evidence_version=_epochs_version,
        hypotheses=_hypotheses_json,
        critical_unknowns=_unknowns_json,
        available_findings=_available_findings,
        budget_used={key.value: value for key, value in budget.used.items()},
        budget_limits={key.value: value for key, value in budget.limits.items()},
        constraints=(
            tuple(sorted(case.task.allowed_operations))
            + tuple(sorted(case.task.denied_operations))
            + tuple(sorted(case.task.excluded_fault_targets))
        ),
    )
    _reasoning = build_reasoning_state(
        case_id=case.case_id,
        config_epoch=epochs.config_epoch or "",
        trace_events=trace.events,
        hypotheses=_hypotheses_json,
    )

    trace.append(
        "diagnosis_stopped",
        {
            "reason": stop.reason,
            "stop_code": stop.code,
            "consecutive_no_progress": no_progress,
            "consecutive_rejections": admission_state["consecutive_rejections"],
            "verification_budget_used": {key.value: value for key, value in budget.used.items()},
            "verification_budget_limits": {
                key.value: value for key, value in budget.limits.items()
            },
            # L4-P1：收口时把持久认识状态落到审计（假设生命周期 + CU 决议）。
            "epistemic_state": _final_epistemic.model_dump(mode="json"),
            # L4-P3：E–C–H 投影、解释审计容器、L5 输入准备。
            "reasoning_state": reasoning_state_projection(_reasoning),
            "explanation_graph": _explanation_graph.model_dump(mode="json"),
            "l5_input": _l5_input.model_dump(mode="json"),
        },
        commit=persist_stop,
    )
    return CaseRunResult(
        case_id=case.case_id,
        status=CaseStatus.ABSTAINED,
        diagnosis_ref=f"diagnosis-trace:{case.case_id}",
        rendered_answer=f"ABSTAINED: {stop.reason}",
        context_pack=pack(),
        diagnosis_trace=tuple(trace.events),
    )
