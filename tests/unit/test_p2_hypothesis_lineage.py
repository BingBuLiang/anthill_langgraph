r"""Phase 2：Hypothesis-level 谱系聚合与 L4 确定性消费（E-C-H 引用）。

本组用例钉住 Phase 2 的核心闭环：

- **聚合**：`Hypothesis (H) --finding_refs--> Finding (C-H 桥) --evidence_refs-->
  Evidence --observation_id--> {oid}`，复用 `ledger.source_observation_ids()` 反同源；
- **不变式 1（同源分组）**：同一物理采样派生多条证据支撑同一假设时，只描述
  “来自一次独立物理采样”，不把同源派生记录重复计权；
- **不变式 2（不删同源事实）**：谱系只做计数，**不删除**同源语义不同的任何事实；
- **不变式 3（重放≠新采集）**：缓存/重放沿用同一 `observation_id`，不会使
  `source_observation_count` 因重放增长；
- **不变式 4（单一充分源不强制补采）**：`NON_INDEPENDENT_SOURCE` 闸门只要求
  “改述”，反馈明确写着不要求再采集；
- **生产消费方**：`diagnosis._review_turn` 确定性消费 `hypothesis_lineage`，把
  “同源多 Findings 被当独立交叉印证”的过度加权（INV-10）拒绝为结构化的
  `HypothesisAdmissionIssue`。

与 `test_p2_lineage.py` 的分工：那边钉**全 Case 级** `evidence_lineage` 生成；
这里钉**假设级**（per-hypothesis）投影、其 `build_context_pack` 装配，以及准入
侧对谱系的确定性消费。
"""

from datetime import UTC, datetime

from anthill.case.budget import BudgetLedger
from anthill.case.context_pack import aggregate_hypothesis_lineage, build_context_pack
from anthill.case.orchestration.diagnosis import _review_turn
from anthill.case.orchestration.verification_admission import stable_claim_id
from anthill.contracts.case import CaseRecord, DiagnosisGoal, TaskContract
from anthill.contracts.claims import AtomicClaim, ClaimScope, ObjectRef
from anthill.contracts.context import CaseContext, ContextNeed, ContextNeedKind, ContextNeedStatus
from anthill.contracts.context_pack import (
    ContextEpochs,
    ContextPack,
    EpochMatch,
    FindingSummary,
    HypothesisLineage,
    PackContextNeeds,
    PackNetworkContext,
    PackScope,
    PackTaskConstraints,
)
from anthill.contracts.enums import (
    BudgetResource,
    CoverageCompleteness,
    EvidenceOrigin,
    NegativeProofStatus,
    ObjectType,
    PredicateName,
    TruthValue,
)
from anthill.contracts.evidence import Coverage, EvaluationContext, EvidenceRecord, VersionAnchor
from anthill.contracts.findings import VerificationFinding
from anthill.contracts.scopes import InvestigationScope, ScopeReadiness
from anthill.diagnosis.general_diagnosis.supervisor import (
    AbstainAction,
    DiagnosisTurn,
    Hypothesis,
    HypothesisAdmissionIssue,
)
from anthill.evidence.ledger import InMemoryEvidenceLedger, source_observation_ids
from anthill.network.capabilities import (
    READ_BGP_PEER_STATUS,
    BgpPeerScope,
    BgpPeerStatusCapability,
    CapabilityRegistry,
)
from anthill.network.context import initial_network_context

_CASE = "case:hyp-lineage"
_EPOCHS = ContextEpochs(config_epoch="config:2", state_epoch="state:2")


# --------------------------------------------------------------------------
# 构造工具
# --------------------------------------------------------------------------
def _evidence(evidence_id: str, observation_id: str, *, device: str = "CE") -> EvidenceRecord:
    domain = BgpPeerScope(device=device, vrf="default", afi_safi="ipv4").domain
    return EvidenceRecord(
        evidence_id=evidence_id,
        observation_id=observation_id,
        case_id=_CASE,
        subject_key=domain,
        fact={"peer_count": 1, "peers": [{"peer": "192.0.2.1", "state": "Established"}]},
        coverage=Coverage(
            domain=domain,
            completeness=CoverageCompleteness.PARTIAL,
            negative_proof=NegativeProofStatus.UNKNOWN,
        ),
        version=VersionAnchor(
            config_epoch="config:2",
            state_epoch="state:2",
            observed_at=datetime(2026, 11, 21, tzinfo=UTC),
        ),
        origin=EvidenceOrigin.OBSERVED_STATE,
        capability=READ_BGP_PEER_STATUS,
        parser_version="frr/test",
    )


def _claim(device: str) -> AtomicClaim:
    return AtomicClaim(
        predicate=PredicateName.EXISTS,
        subject=ObjectRef(
            object_type=ObjectType.BGP_PEER,
            identity={"device": device, "peer": "192.0.2.1", "vrf": "default"},
        ),
        scope=ClaimScope(device=device),
    )


def _finding(
    finding_id: str,
    device: str,
    evidence_refs: list[str],
    *,
    truth: TruthValue = TruthValue.TRUE,
    claim_id: str | None = None,
) -> VerificationFinding:
    return VerificationFinding(
        finding_id=finding_id,
        claim_id=claim_id if claim_id is not None else f"claim:{finding_id}",
        evaluation=EvaluationContext(
            config_epoch="config:2", state_epoch="state:2", checker_model_version="bgp-1"
        ),
        predicate_truth=truth,
        assertion_truth=truth,
        evidence_refs=evidence_refs,
        checker_version="bgp-1",
    )


def _finding_summary(finding: VerificationFinding) -> FindingSummary:
    return FindingSummary(claim=_claim("CE"), finding=finding, epoch_match=EpochMatch.MATCH)


def _summary_for(finding_ids: list[str], records: list[EvidenceRecord]) -> list[FindingSummary]:
    """按 `finding_id 索引 -> 对应证据` 构造 FindingSummary 列表（E-C-H 的 C-H 桥）。

    第 i 条 Finding 引用 `records[i % len(records)]`，方便用例直接断言同源/跨源组合。
    """
    summaries: list[FindingSummary] = []
    for index, fid in enumerate(finding_ids):
        record = records[index % len(records)]
        summaries.append(
            FindingSummary(
                claim=_claim("CE"),
                finding=_finding(fid, "CE", [record.evidence_id]),
                epoch_match=EpochMatch.MATCH,
            )
        )
    return summaries


def _ledger(records: list[EvidenceRecord]) -> InMemoryEvidenceLedger:
    ledger = InMemoryEvidenceLedger()
    for record in records:
        ledger.append_once(record)
    return ledger


def _hypothesis(ref: str, *, finding_refs=(), assessment="PROPOSED") -> Hypothesis:
    return Hypothesis(
        ref=ref,
        mechanism=f"{ref} mechanism",
        rationale=f"{ref} rationale",
        assessment=assessment,
        finding_refs=finding_refs,
        fault_targets=(),
    )


def _task() -> TaskContract:
    return TaskContract(
        question="Check CE's BGP neighbors",
        goal=DiagnosisGoal.single_symptom("BGP adjacency lost", object_hints=("CE",)),
        readable_devices=frozenset({"CE", "ISP"}),
        denied_read_devices=frozenset(),
        excluded_fault_targets=frozenset(),
        allowed_operations=frozenset({READ_BGP_PEER_STATUS}),
    )


def _pack(finding_summaries: tuple[FindingSummary, ...] = ()) -> ContextPack:
    return ContextPack(
        case_id=_CASE,
        diagnosis_goal=DiagnosisGoal.single_symptom("BGP adjacency lost"),
        task_constraints=PackTaskConstraints(
            revision=0,
            readable_devices=(),
            denied_read_devices=(),
            excluded_fault_targets=(),
            allowed_operations=(),
            denied_operations=(),
        ),
        investigation_scope=PackScope(
            scope_id="scope:t",
            revision=0,
            readiness=ScopeReadiness.READY,
            readiness_detail="",
            observation_targets=(),
            fault_search_targets=(),
            frontier_targets=(),
            protocol_domains=(),
            candidate_domains=(),
        ),
        target_epochs=_EPOCHS,
        network_context=PackNetworkContext(revision=0, relevant_relations=()),
        context_needs=PackContextNeeds(revision=0),
        evidence_summary=(),
        finding_summary=finding_summaries,
        available_capabilities=(),
        budget_stage="VERIFICATION",
        remaining_budget={},
    )


def _materials(records: list[EvidenceRecord], findings=()) -> dict:
    ledger = _ledger(records)
    case = CaseRecord(
        case_id=_CASE,
        task=_task(),
    )
    scope = InvestigationScope(
        scope_id="scope:pack", case_id=_CASE, revision=1, observation_targets=frozenset({"CE"})
    )
    context = CaseContext(
        case_id=_CASE,
        revision=1,
        needs=(
            ContextNeed(
                need_id="need:ce",
                case_id=_CASE,
                kind=ContextNeedKind.LOGICAL_RELATION,
                question="Which neighbors are on CE?",
                purpose="locate the reported adjacency",
                related_object_hints=("CE",),
                status=ContextNeedStatus.PENDING,
            ),
        ),
    )
    budget = BudgetLedger({BudgetResource.NETWORK_READ: 3})
    budget.reserve("in-flight", {BudgetResource.NETWORK_READ: 1})
    capabilities = CapabilityRegistry(
        [BgpPeerStatusCapability(parser_version="frr/test", semantic_model_version="frr/test")]
    )
    return dict(
        case=case,
        scope=scope,
        context=context,
        network_view=initial_network_context(_CASE),
        ledger=ledger,
        capabilities=capabilities,
        budget=budget,
        budget_stage="VERIFICATION",
        epochs=_EPOCHS,
        findings=findings,
    )


# --------------------------------------------------------------------------
# 聚合（聚合器 / 不变式 1、2、3）
# --------------------------------------------------------------------------
def test_hypothesis_lineage_aggregates_same_source_across_findings() -> None:
    """E-C-H：H 引用 F1+F2，F1/F2 的证据来自同一次物理采样，聚合为一次采样。"""
    e1 = _evidence("ev:a", "obs:1")
    e2 = _evidence("ev:b", "obs:1")
    finding_summaries = _summary_for(["finding:f1", "finding:f2"], [e1, e2])

    projections = aggregate_hypothesis_lineage(
        {"H1": ["finding:f1", "finding:f2"]}, finding_summaries, [e1, e2]
    )

    (projection,) = projections
    assert projection.hypothesis_ref == "H1"
    lineage = projection.lineage
    # 两条证据 = 一次物理采样。
    assert lineage.evidence_count == 2
    assert lineage.source_observation_count == 1
    assert lineage.shared_source_evidence_count == 2
    assert lineage.unique_source_evidence_count == 0
    (group,) = lineage.known_shared_sources
    assert group.observation_id == "obs:1"
    assert set(group.evidence_ids) == {"ev:a", "ev:b"}
    # 单一源观测 → 不存在需要评估“跨源独立”的对子。
    assert lineage.independence_unknown is False


def test_hypothesis_lineage_reuses_source_observation_ids() -> None:
    """聚合复用的正是 `ledger.source_observation_ids`：源集合=反同源冻结集。"""
    e1 = _evidence("ev:a", "obs:1")
    e2 = _evidence("ev:b", "obs:1")
    summaries = _summary_for(["finding:f1", "finding:f2"], [e1, e2])

    projections = aggregate_hypothesis_lineage(
        {"H1": ["finding:f1", "finding:f2"]}, summaries, [e1, e2]
    )

    records = [e1, e2]
    assert source_observation_ids(records) == frozenset({"obs:1"})
    (projection,) = projections
    assert projection.lineage.source_observation_count == len(source_observation_ids(records))
    # 消费路径本身就是 `source_observation_ids` 的反同源视图（INV-10 / §5.5）。
    assert projection.lineage.deduplication_note  # 非空说明去重说明随投影一起给出


def test_hypothesis_lineage_keeps_distinct_facts_of_same_source() -> None:
    """不变式 2：同源语义不同的事实不被删除，只影响计权。"""
    e1 = _evidence("ev:peer-a", "obs:shared")
    e2 = _evidence("ev:peer-b", "obs:shared")
    e2 = e2.model_copy(
        update={
            "evidence_id": "ev:peer-b",
            "fact": {"peer_count": 1, "peers": [{"peer": "198.51.100.1", "state": "Idle"}]},
        }
    )
    summaries = _summary_for(["finding:f1", "finding:f2"], [e1, e2])

    projections = aggregate_hypothesis_lineage(
        {"H1": ["finding:f1", "finding:f2"]}, summaries, [e1, e2]
    )

    (projection,) = projections
    # 两条事实都在谱系里统计；没有任何一条被删除。
    assert projection.lineage.evidence_count == 2
    assert projection.lineage.source_observation_count == 1
    (group,) = projection.lineage.known_shared_sources
    assert set(group.evidence_ids) == {"ev:peer-a", "ev:peer-b"}
    # 底账也一条不少（聚合不改写任何 EvidenceRecord）。
    ledger = _ledger([e1, e2])
    assert {record.evidence_id for record in ledger.active_for_case(_CASE)} == {
        "ev:peer-a",
        "ev:peer-b",
    }


def test_cache_replay_shares_observation_and_does_not_grow_source_count() -> None:
    """不变式 3：缓存/重放沿用同一 `observation_id`，不新增物理采集。"""
    e1 = _evidence("ev:a", "obs:1")
    e2 = _evidence("ev:b", "obs:1")
    # 重放：同一观测数据被再次持久化（新 evidence_id、同一 observation_id）。
    replay = _evidence("ev:replay", "obs:1")
    summaries = _summary_for(["finding:f1", "finding:f2", "finding:f3"], [e1, e2, replay])

    projections = aggregate_hypothesis_lineage(
        {"H1": ["finding:f1", "finding:f2", "finding:f3"]}, summaries, [e1, e2, replay]
    )

    (projection,) = projections
    # 三次派生的证据记录数 3，但物理采样仍只有 1 次——重放不新增采集。
    assert projection.lineage.evidence_count == 3
    assert projection.lineage.source_observation_count == 1
    assert projection.lineage.shared_source_evidence_count == 3


# --------------------------------------------------------------------------
# 无采集副作用 / 闸门反馈（不变式 4）
# --------------------------------------------------------------------------
def test_single_sufficient_source_directs_reword_not_reacquisition() -> None:
    """不变式 4：单一充分源不强制补采——聚合不产生读取计划，闸门反馈明确“不要求再采集”。"""
    e1 = _evidence("ev:a", "obs:1")
    e2 = _evidence("ev:b", "obs:1")
    summaries = _summary_for(["finding:f1", "finding:f2"], [e1, e2])

    projections = aggregate_hypothesis_lineage(
        {"H1": ["finding:f1", "finding:f2"]}, summaries, [e1, e2]
    )
    (projection,) = projections
    # 投影不含任何“读取计划/查询选项”类字段：谱系只描述，不生成采集动作。
    dumped = projection.model_dump(exclude_defaults=True)
    assert "query_options" not in dumped and "operations" not in dumped

    verdict = _review_turn(
        _turn(hypotheses=(_hypothesis("H1", finding_refs=("finding:f1", "finding:f2")),)),
        context=_pack(finding_summaries=tuple(summaries)),
        task=_task(),
        known_hypotheses=set(),
        revision=0,
        required_stop=None,
        hypothesis_lineage=projections,
    )
    assert verdict is not None
    issue = HypothesisAdmissionIssue.model_validate(verdict.feedback)
    # 修复路径是“改述”，不是“补采”。
    assert "No re-acquisition is required" in issue.reason
    assert issue.retryable is True


# --------------------------------------------------------------------------
# 准入闸门（`_review_turn` 确定性消费）
# --------------------------------------------------------------------------
def _turn(*, hypotheses: tuple[Hypothesis, ...]) -> DiagnosisTurn:
    return DiagnosisTurn(
        hypotheses=hypotheses,
        critical_unknowns=(),
        action=AbstainAction(reason="unit-test abstain placeholder"),
    )


def test_review_turn_rejects_same_source_multi_finding_hypothesis() -> None:
    """同源多 Finding 被当独立交叉印证 → 结构化 `NON_INDEPENDENT_SOURCE` 拒绝。"""
    e1 = _evidence("ev:a", "obs:1")
    e2 = _evidence("ev:b", "obs:1")
    summaries = _summary_for(["finding:f1", "finding:f2"], [e1, e2])
    summaries[1] = summaries[1].model_copy(
        update={"finding": summaries[1].finding.model_copy(update={"evidence_refs": ["ev:b"]})}
    )
    hypotheses = (_hypothesis("H1", finding_refs=("finding:f1", "finding:f2")),)
    lineage = aggregate_hypothesis_lineage(
        {h.ref: h.finding_refs for h in hypotheses}, summaries, [e1, e2]
    )

    verdict = _review_turn(
        _turn(hypotheses=hypotheses),
        context=_pack(finding_summaries=tuple(summaries)),
        task=_task(),
        known_hypotheses=set(),
        revision=0,
        required_stop=None,
        hypothesis_lineage=lineage,
    )

    assert verdict is not None
    assert verdict.reason == "NON_INDEPENDENT_SOURCE"
    assert verdict.rejected_hypothesis_refs == ("H1",)
    issue = HypothesisAdmissionIssue.model_validate(verdict.feedback)
    assert issue.code == "NON_INDEPENDENT_SOURCE"
    assert issue.rejected_hypothesis_refs == ("H1",)
    assert issue.retryable is True
    # 拒绝理由落到具体证据：被识别出的共享源证据被点名。
    assert "ev:a" in issue.reason and "ev:b" in issue.reason


def test_review_turn_accepts_single_finding_single_source() -> None:
    """单一充分源：一条 Finding、一个源观测 → 准入放行（不要求更多采集）。"""
    e1 = _evidence("ev:a", "obs:1")
    summaries = _summary_for(["finding:f1"], [e1])
    hypotheses = (_hypothesis("H1", finding_refs=("finding:f1",)),)
    lineage = aggregate_hypothesis_lineage(
        {h.ref: h.finding_refs for h in hypotheses}, summaries, [e1]
    )

    verdict = _review_turn(
        _turn(hypotheses=hypotheses),
        context=_pack(finding_summaries=tuple(summaries)),
        task=_task(),
        known_hypotheses=set(),
        revision=0,
        required_stop=None,
        hypothesis_lineage=lineage,
    )
    assert verdict is None


def test_review_turn_accepts_multi_finding_across_independent_sources() -> None:
    """跨独立源采样的多 Finding：源观测数 > 1，不触发同源过度加权拒绝。"""
    e1 = _evidence("ev:a", "obs:1", device="CE")
    e2 = _evidence("ev:b", "obs:2", device="CE")
    summaries = _summary_for(["finding:f1", "finding:f2"], [e1, e2])
    hypotheses = (_hypothesis("H1", finding_refs=("finding:f1", "finding:f2")),)
    lineage = aggregate_hypothesis_lineage(
        {h.ref: h.finding_refs for h in hypotheses}, summaries, [e1, e2]
    )

    (projection,) = lineage
    assert projection.lineage.source_observation_count == 2
    verdict = _review_turn(
        _turn(hypotheses=hypotheses),
        context=_pack(finding_summaries=tuple(summaries)),
        task=_task(),
        known_hypotheses=set(),
        revision=0,
        required_stop=None,
        hypothesis_lineage=lineage,
    )
    assert verdict is None


def test_review_turn_lenient_without_lineage_projection() -> None:
    """未提供谱系投影时，闸门静默放行（默认空元组，兼容既有调用方）。"""
    e1 = _evidence("ev:a", "obs:1")
    e2 = _evidence("ev:b", "obs:1")
    summaries = _summary_for(["finding:f1", "finding:f2"], [e1, e2])
    hypotheses = (_hypothesis("H1", finding_refs=("finding:f1", "finding:f2")),)

    verdict = _review_turn(
        _turn(hypotheses=hypotheses),
        context=_pack(finding_summaries=tuple(summaries)),
        task=_task(),
        known_hypotheses=set(),
        revision=0,
        required_stop=None,
    )
    assert verdict is None


# --------------------------------------------------------------------------
# 打包器投影（生产装配）
# --------------------------------------------------------------------------
def test_context_pack_projects_hypothesis_lineage() -> None:
    """`build_context_pack(hypotheses=...)` 投影假设级谱系；缺省为空元组。"""
    e1 = _evidence("ev:a", "obs:1")
    e2 = _evidence("ev:b", "obs:1")
    claim = _claim("CE")
    claim_id = stable_claim_id(_CASE, claim)
    findings = (
        (claim, _finding("finding:f1", "CE", ["ev:a"], claim_id=claim_id)),
        (claim, _finding("finding:f2", "CE", ["ev:b"], claim_id=claim_id)),
    )
    pack = build_context_pack(
        **_materials([e1, e2], findings=findings),
        hypotheses={"H1": ["finding:f1", "finding:f2"]},
    )

    assert len(pack.hypothesis_lineage) == 1
    (projection,) = pack.hypothesis_lineage
    assert isinstance(projection, HypothesisLineage)
    assert projection.hypothesis_ref == "H1"
    assert projection.lineage.source_observation_count == 1
    assert projection.lineage.evidence_count == 2
    # 往返保持。
    restored = HypothesisLineage.model_validate_json(projection.model_dump_json())
    assert restored == projection

    # 没有假设时不产出任何条目（默认空元组）。
    empty = build_context_pack(**_materials([e1, e2], findings=findings))
    assert empty.hypothesis_lineage == ()
