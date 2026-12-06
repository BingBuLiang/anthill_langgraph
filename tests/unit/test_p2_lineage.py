r"""P2-1：证据 Lineage 反同源去重消费（`source_observation_ids` → L4 上下文视图）。

**核心语义（INV-10 / §5.5）**

同一次观测（一个 Source Observation）可以派生出多条 `EvidenceRecord`。在“多次
独立交叉验证”的评估里，这些记录来自同一物理采样，**必须按源去重计权**，否则会
把同一次采样重复计数。本组用例钉住 `ContextPack.evidence_lineage` 与
`EvidenceSummary.shared_source_evidence_count` 的生成。

**不能混同的事**

- 共享同一来源只影响“独立计权”，**不影响事实是否已观察**——共享来源的两条
  语义不同的事实都必须保留，不能删除；
- 不同 `observation_id` **不等于统计独立**：跨源独立性受同设备重复采集、版本
  相关性等因素影响，Lineage 无法确认，因此只要存在多于一个源观测，
  `independence_unknown` 就是 `True`（保守标记）。

本组测试只做**确定性可断言**的部分：同源已知非独立、跨源独立性未知、
派生记录不因去重而丢失。
"""

from datetime import UTC, datetime

from anthill.case.budget import BudgetLedger
from anthill.case.context_pack import build_context_pack
from anthill.contracts.case import CaseRecord, DiagnosisGoal, TaskContract
from anthill.contracts.context import CaseContext, ContextNeed, ContextNeedKind, ContextNeedStatus
from anthill.contracts.context_pack import ContextEpochs, EvidenceLineage
from anthill.contracts.enums import (
    BudgetResource,
    CoverageCompleteness,
    EvidenceOrigin,
    NegativeProofStatus,
)
from anthill.contracts.evidence import Coverage, EvidenceRecord, VersionAnchor
from anthill.contracts.scopes import InvestigationScope
from anthill.evidence.ledger import InMemoryEvidenceLedger, source_observation_ids
from anthill.network.capabilities import (
    READ_BGP_PEER_STATUS,
    BgpPeerScope,
    BgpPeerStatusCapability,
    CapabilityRegistry,
)
from anthill.network.context import initial_network_context

_CASE = "case:pack"
_EPOCHS = ContextEpochs(config_epoch="config:2", state_epoch="state:2")


def _evidence(evidence_id: str, observation_id: str, *, device: str = "CE") -> EvidenceRecord:
    subject = BgpPeerScope(device=device, vrf="default", afi_safi="ipv4").domain
    return EvidenceRecord(
        evidence_id=evidence_id,
        observation_id=observation_id,
        case_id=_CASE,
        subject_key=subject,
        fact={"peer_count": 1, "peers": [{"peer": "192.0.2.1", "state": "Established"}]},
        coverage=Coverage(
            domain=subject,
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


def _materials(records: list[EvidenceRecord]) -> dict:
    ledger = InMemoryEvidenceLedger()
    for record in records:
        ledger.append_once(record)
    case = CaseRecord(
        case_id=_CASE,
        task=TaskContract(
            question="Check CE's BGP neighbors",
            goal=DiagnosisGoal.single_symptom("BGP adjacency lost", object_hints=("CE",)),
            readable_devices=frozenset({"CE", "ISP"}),
            allowed_operations=frozenset({READ_BGP_PEER_STATUS}),
        ),
    )
    scope = InvestigationScope(
        scope_id="scope:pack",
        case_id=_CASE,
        revision=1,
        observation_targets=frozenset({"CE"}),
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
        budget_stage="INITIALIZATION",
        epochs=_EPOCHS,
    )


def test_same_source_is_deduplicated_not_independent() -> None:
    """同一源观测派生的两条证据：按源去重，明确为已知共享（非独立）。"""
    shared = _evidence("ev:a", "obs:1", device="CE")
    also_shared = _evidence("ev:b", "obs:1", device="CE")
    assert shared.evidence_id != also_shared.evidence_id

    pack = build_context_pack(**_materials([shared, also_shared]))
    lineage = pack.evidence_lineage

    assert lineage.evidence_count == 2
    # 两次派生只对应一次物理采样。
    assert lineage.source_observation_count == 1
    assert source_observation_ids([shared, also_shared]) == frozenset({"obs:1"})
    assert lineage.shared_source_evidence_count == 2
    assert lineage.unique_source_evidence_count == 0
    assert [g.observation_id for g in lineage.known_shared_sources] == ["obs:1"]
    (group,) = lineage.known_shared_sources
    assert group.evidence_count == 2
    assert set(group.evidence_ids) == {"ev:a", "ev:b"}
    # 只有一个源观测，不存在需要评估“跨源独立性”的对子。
    assert lineage.independence_unknown is False

    by_id = {item.evidence_id: item for item in pack.evidence_summary}
    assert by_id["ev:a"].shared_source_evidence_count == 2
    assert by_id["ev:b"].shared_source_evidence_count == 2


def test_same_source_never_drops_semantically_distinct_facts() -> None:
    """共享来源的语义不同事实都保留：去重只影响计权，不删除任何事实。"""
    src1 = _evidence("ev:peer-a", "obs:shared", device="CE")
    src2 = _evidence("ev:peer-b", "obs:shared", device="CE")
    src2 = src2.model_copy(
        update={
            "evidence_id": "ev:peer-b",
            # 语义不同：同一条源观测派生出的另一个邻居事实。
            "fact": {"peer_count": 1, "peers": [{"peer": "198.51.100.1", "state": "Idle"}]},
        }
    )

    pack = build_context_pack(**_materials([src1, src2]))

    by_id = {item.evidence_id: item for item in pack.evidence_summary}
    assert set(by_id) == {"ev:peer-a", "ev:peer-b"}
    assert by_id["ev:peer-a"].observation_id == "obs:shared"
    assert by_id["ev:peer-b"].observation_id == "obs:shared"
    assert pack.evidence_lineage.shared_source_evidence_count == 2


def test_distinct_observations_are_not_claimed_independent() -> None:
    """不同 `observation_id` 不等于统计独立：独立未知必须保守标记。"""
    a = _evidence("ev:a", "obs:1", device="CE")
    b = _evidence("ev:b", "obs:2", device="ISP")
    b = b.model_copy(
        update={
            "subject_key": BgpPeerScope(device="ISP", vrf="default", afi_safi="ipv4").domain,
            "fact": {"peer_count": 1, "peers": [{"peer": "203.0.113.1", "state": "Idle"}]},
        }
    )

    pack = build_context_pack(**_materials([a, b]))
    lineage = pack.evidence_lineage

    assert lineage.evidence_count == 2
    assert lineage.source_observation_count == 2
    assert lineage.shared_source_evidence_count == 0
    assert lineage.unique_source_evidence_count == 2
    assert lineage.known_shared_sources == ()
    # 关键：不同源 ≠ 独立；无法从 Lineage 断言统计独立性。
    assert lineage.independence_unknown is True
    assert "statistical independence" in lineage.deduplication_note.casefold()


def test_pack_surfaces_lineage_to_the_model_layer() -> None:
    """`ContextPack` 的 `evidence_lineage` 随模型投影一起序列化（L4 可消费）。"""
    pack = build_context_pack(**_materials([_evidence("ev:a", "obs:1", device="CE")]))

    serialized = pack.model_dump(mode="json")
    lineage = serialized["evidence_lineage"]
    assert isinstance(lineage, dict)
    assert lineage["evidence_count"] == 1
    assert lineage["source_observation_count"] == 1
    # 往返保持（StrictModel 可严格反序列化）。
    assert EvidenceLineage.model_validate(pack.evidence_lineage) == pack.evidence_lineage
