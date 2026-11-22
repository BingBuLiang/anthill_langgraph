r"""P2-C2 / P3-A：Context Need 的回答条件、充分性判断与提交边界。

这些测试固定六件事：

1. **评估不改状态**：`evaluate_context_need()` 只返回结论，`CaseContext` 版本不动；
2. **相关不等于充分**：报告连接、端点不完整、类型不对，都停在 `PARTIAL`；
3. **回答条件先于材料**：没有确定性条件的类型（协议上下文、设计意图）一律不判充分；
4. **对象身份可以由设备目录回答**：但只限设备级身份，且必须带来源、版本不冲突；
5. **证据不是关系 ID**：`supporting_refs` 只包含 Ledger 中真实存在的 `evidence_id`，
   或在目录作答时包含目录的来源引用；
6. **提交是单独动作**：只有 `SUFFICIENT` 才会 `RESOLVED`，且引用即评估给出的材料。
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from anthill.case.inventory import AttestedInventory, attested_inventory
from anthill.case.need_evaluation import (
    AssessmentReason,
    ContextNeedAssessment,
    NeedCoverage,
    NeedEvaluationContext,
    evaluate_context_need,
    resolve_answer_requirement,
    resolve_need_if_sufficient,
)
from anthill.contracts.claims import ObjectRef
from anthill.contracts.context import CaseContext, ContextNeed, ContextNeedKind
from anthill.contracts.enums import (
    CoverageCompleteness,
    EvidenceOrigin,
    NegativeProofStatus,
    ObjectType,
)
from anthill.contracts.errors import ContractViolation
from anthill.contracts.evidence import Coverage, EvidenceRecord, VersionAnchor
from anthill.contracts.relations import (
    NetworkRelation,
    NetworkRelationKind,
    NetworkRelationType,
    RelationOrigin,
)
from anthill.contracts.scopes import NeedAnswerTarget
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.network.context import NetworkContextView, initial_network_context, register_relations

_CASE = "case:need-evaluation"
_NOW = datetime(2026, 1, 1, tzinfo=UTC)
_ANCHOR = VersionAnchor(config_epoch="cfg-1", state_epoch="state-1", observed_at=_NOW)

_CE_ETH1 = ObjectRef(object_type=ObjectType.INTERFACE, identity={"device": "CE", "name": "eth1"})
_ISP_ETH1 = ObjectRef(object_type=ObjectType.INTERFACE, identity={"device": "ISP", "name": "eth1"})
_CE_ETH1_UNNAMED = ObjectRef(object_type=ObjectType.INTERFACE, identity={"device": "CE"})
_ISP_ETH1_UNNAMED = ObjectRef(object_type=ObjectType.INTERFACE, identity={"device": "ISP"})
_CE_VRRP = ObjectRef(
    object_type=ObjectType.VRRP_INSTANCE,
    identity={"device": "CE", "interface": "Vlanif120", "vrid": "42", "family": "ipv4"},
)


def _need(
    kind: ContextNeedKind,
    hints: tuple[str, ...] = ("CE", "ISP"),
) -> ContextNeed:
    return ContextNeed(
        need_id="need:1",
        case_id=_CASE,
        kind=kind,
        question="Which concrete context answers this question?",
        purpose="drive the next investigation step",
        related_object_hints=hints,
        related_symptom_indices=(0,),
    )


def _context(*needs: ContextNeed) -> CaseContext:
    return CaseContext(case_id=_CASE, needs=needs or (_need(ContextNeedKind.PHYSICAL_ADJACENCY),))


def _view(*relations: NetworkRelation) -> NetworkContextView:
    return register_relations(initial_network_context(_CASE), relations).view


def _ledger(*records: EvidenceRecord) -> InMemoryEvidenceLedger:
    ledger = InMemoryEvidenceLedger()
    for record in records:
        ledger.append_once(record)
    return ledger


def _evidence(
    evidence_id: str = "evidence:lldp:1",
    *,
    config_epoch: str | None = "cfg-1",
    state_epoch: str | None = "state-1",
    case_id: str = _CASE,
) -> EvidenceRecord:
    return EvidenceRecord(
        evidence_id=evidence_id,
        observation_id="obs:1",
        case_id=case_id,
        subject_key='["INTERFACE","CE","eth1"]',
        fact={"adjacent": True},
        coverage=Coverage(
            domain="CE/eth1/lldp",
            completeness=CoverageCompleteness.COMPLETE,
            negative_proof=NegativeProofStatus.OPEN_WORLD,
        ),
        version=VersionAnchor(
            config_epoch=config_epoch, state_epoch=state_epoch, observed_at=_NOW
        ),
        origin=EvidenceOrigin.OBSERVED_STATE,
        parser_version="lldp/1",
    )


def _link(
    *,
    relation_id: str = "rel:link",
    source: ObjectRef = _CE_ETH1,
    target: ObjectRef = _ISP_ETH1,
    origin: RelationOrigin = RelationOrigin.OBSERVATION_DERIVED,
    source_refs: tuple[str, ...] = ("evidence:lldp:1",),
    anchor: VersionAnchor | None = _ANCHOR,
) -> NetworkRelation:
    return NetworkRelation(
        relation_id=relation_id,
        case_id=_CASE,
        kind=NetworkRelationKind.PHYSICAL,
        relation_type=NetworkRelationType.PHYSICAL_LINK,
        source_object=source,
        target_object=target,
        origin=origin,
        source_refs=source_refs,
        version_anchor=anchor,
    )


def _reported_link() -> NetworkRelation:
    return NetworkRelation(
        relation_id="rel:reported",
        case_id=_CASE,
        kind=NetworkRelationKind.UNSPECIFIED,
        relation_type=NetworkRelationType.REPORTED_CONNECTIVITY,
        source_object=ObjectRef(object_type=ObjectType.DEVICE, identity={"device": "CE"}),
        target_object=ObjectRef(object_type=ObjectType.DEVICE, identity={"device": "ISP"}),
        origin=RelationOrigin.USER_REPORTED,
        source_refs=("reported-context:0",),
    )


def _vrrp_binding() -> NetworkRelation:
    return NetworkRelation(
        relation_id="rel:vrrp",
        case_id=_CASE,
        kind=NetworkRelationKind.LOGICAL,
        relation_type=NetworkRelationType.VRRP_INSTANCE_ON_INTERFACE,
        source_object=_CE_VRRP,
        target_object=_CE_ETH1,
        origin=RelationOrigin.OBSERVATION_DERIVED,
        source_refs=("evidence:vrrp:1",),
        version_anchor=_ANCHOR,
    )


# ---------------------------------------------------------------- sufficient


def test_applicable_evidence_backed_link_is_sufficient() -> None:
    need = _need(ContextNeedKind.PHYSICAL_ADJACENCY)
    assessment = evaluate_context_need(
        need,
        network_view=_view(_link()),
        ledger=_ledger(_evidence()),
        context=NeedEvaluationContext(config_epoch="cfg-1", state_epoch="state-1"),
    )

    assert assessment.coverage is NeedCoverage.SUFFICIENT
    assert assessment.sufficient
    assert assessment.reason is AssessmentReason.COVERED
    assert assessment.supporting_refs == ("evidence:lldp:1",)
    # 关系记录身份是投影，不是证据。
    assert "rel:link" not in assessment.supporting_refs
    assert assessment.considered_relation_ids == ("rel:link",)


def test_logical_binding_with_complete_identity_is_sufficient() -> None:
    need = _need(ContextNeedKind.LOGICAL_RELATION, hints=("Vlanif120", "42"))
    assessment = evaluate_context_need(
        need,
        network_view=_view(_vrrp_binding()),
        ledger=_ledger(_evidence("evidence:vrrp:1")),
    )

    assert assessment.coverage is NeedCoverage.SUFFICIENT
    assert assessment.supporting_refs == ("evidence:vrrp:1",)


# ------------------------------------------------------- related but not enough


def test_reported_connection_is_partial_and_never_resolves_the_need() -> None:
    need = _need(ContextNeedKind.PHYSICAL_ADJACENCY)
    context = _context(need)
    assessment = evaluate_context_need(
        need, network_view=_view(_reported_link()), ledger=_ledger()
    )

    assert assessment.coverage is NeedCoverage.PARTIAL
    assert assessment.reason is AssessmentReason.SOURCE_NOT_EVIDENCE
    assert assessment.supporting_refs == ()
    # PARTIAL 不提交：需求状态与 Case Context 版本都不动。
    assert resolve_need_if_sufficient(context, assessment) is context
    record = context.need("need:1")
    assert record is not None
    assert record.status.value == "PENDING"


def test_incomplete_endpoint_identity_is_partial() -> None:
    need = _need(ContextNeedKind.PHYSICAL_ADJACENCY)
    assessment = evaluate_context_need(
        need,
        network_view=_view(_link(source=_CE_ETH1_UNNAMED, target=_ISP_ETH1_UNNAMED)),
        ledger=_ledger(_evidence()),
    )

    assert assessment.coverage is NeedCoverage.PARTIAL
    assert assessment.reason is AssessmentReason.IDENTITY_INCOMPLETE


def test_relation_without_real_evidence_is_partial() -> None:
    need = _need(ContextNeedKind.PHYSICAL_ADJACENCY)
    assessment = evaluate_context_need(
        need,
        network_view=_view(_link(source_refs=("observation:obs:1",))),
        ledger=_ledger(),
    )

    assert assessment.coverage is NeedCoverage.PARTIAL
    # 观测 ID 解释不了关系内容：没有对应证据记录就不能当回答依据。
    assert assessment.reason is AssessmentReason.SOURCE_NOT_EVIDENCE
    assert assessment.supporting_refs == ()


def test_protocol_context_has_no_deterministic_answer_criterion() -> None:
    need = _need(ContextNeedKind.PROTOCOL_CONTEXT, hints=("Vlanif120",))
    assessment = evaluate_context_need(
        need,
        network_view=_view(_vrrp_binding()),
        ledger=_ledger(_evidence("evidence:vrrp:1")),
    )

    # P3-A：这条需求需要实例运行状态，而关系视图不携带它。停在 PARTIAL 并明确
    # 记录“还没有判定标准”，而不是靠类型匹配谎称已回答。
    assert assessment.coverage is NeedCoverage.PARTIAL
    assert assessment.reason is AssessmentReason.NO_DETERMINISTIC_ANSWER_CRITERION
    assert assessment.supporting_refs == ()
    assert resolve_answer_requirement(need) is None


def test_intent_clarification_has_no_deterministic_answer_criterion() -> None:
    need = _need(ContextNeedKind.INTENT_CLARIFICATION, hints=())
    assessment = evaluate_context_need(
        need, network_view=_view(_link()), ledger=_ledger(_evidence())
    )

    assert assessment.coverage is NeedCoverage.PARTIAL
    assert assessment.reason is AssessmentReason.NO_DETERMINISTIC_ANSWER_CRITERION


def test_reported_connectivity_is_relevant_but_not_decisive_for_adjacency() -> None:
    need = _need(ContextNeedKind.PHYSICAL_ADJACENCY)
    requirement = resolve_answer_requirement(need)

    assert requirement is not None
    # 报告连接与“物理邻接”相关，却不在决定性集合里。
    assert NetworkRelationType.REPORTED_CONNECTIVITY not in requirement.relation_types
    assert requirement.relation_types == {NetworkRelationType.PHYSICAL_LINK}


def test_no_relation_that_mentions_the_asked_objects_is_insufficient() -> None:
    need = _need(ContextNeedKind.PHYSICAL_ADJACENCY, hints=("SERVER",))
    assessment = evaluate_context_need(
        need, network_view=_view(_link()), ledger=_ledger(_evidence())
    )

    assert assessment.coverage is NeedCoverage.INSUFFICIENT
    assert assessment.reason is AssessmentReason.NO_RELEVANT_CONTEXT
    assert assessment.considered_relation_ids == ()


# ------------------------------------------------------- object identity (P3-A)


def _inventory(config_epoch: str | None = "cfg-1") -> AttestedInventory:
    return attested_inventory(
        lab_name="anthill-lab",
        devices={"ce", "isp", "origin"},
        config_epoch=config_epoch,
    )


def test_object_identity_is_answered_by_the_attested_inventory() -> None:
    need = _need(ContextNeedKind.OBJECT_IDENTITY, hints=("CE",))
    assessment = evaluate_context_need(
        need,
        network_view=_view(),
        ledger=_ledger(),
        inventory=_inventory(),
    )

    assert assessment.coverage is NeedCoverage.SUFFICIENT
    assert assessment.reason is AssessmentReason.COVERED
    # 回答引用是目录工件，不是任何关系记录身份。
    assert assessment.supporting_refs == ("inventory:clab:anthill-lab",)
    assert assessment.considered_relation_ids == ()


def test_inventory_answer_survives_the_commit_step() -> None:
    need = _need(ContextNeedKind.OBJECT_IDENTITY, hints=("CE",))
    context = _context(need)
    assessment = evaluate_context_need(
        need, network_view=_view(), ledger=_ledger(), inventory=_inventory()
    )

    resolved = resolve_need_if_sufficient(context, assessment)

    record = resolved.need("need:1")
    assert record is not None
    assert record.status.value == "RESOLVED"
    assert record.resolution_refs == ("inventory:clab:anthill-lab",)


def test_inventory_does_not_answer_a_finer_object_identity() -> None:
    need = _need(ContextNeedKind.OBJECT_IDENTITY, hints=("CE", "eth1"))
    assessment = evaluate_context_need(
        need, network_view=_view(), ledger=_ledger(), inventory=_inventory()
    )

    # 线索里带接口名：问的是接口，目录只覆盖设备级身份。
    assert assessment.coverage is NeedCoverage.INSUFFICIENT
    assert assessment.supporting_refs == ()


def test_inventory_without_the_asked_device_is_not_an_answer() -> None:
    need = _need(ContextNeedKind.OBJECT_IDENTITY, hints=("SERVER",))
    assessment = evaluate_context_need(
        need, network_view=_view(), ledger=_ledger(), inventory=_inventory()
    )

    assert assessment.coverage is NeedCoverage.INSUFFICIENT
    assert assessment.reason is AssessmentReason.NO_RELEVANT_CONTEXT


def test_inventory_is_not_used_for_adjacency_needs() -> None:
    need = _need(ContextNeedKind.PHYSICAL_ADJACENCY, hints=("CE", "ISP"))
    assessment = evaluate_context_need(
        need, network_view=_view(), ledger=_ledger(), inventory=_inventory()
    )

    # 设备目录知道“有 CE 和 ISP”，不说明它们相连。
    assert assessment.coverage is NeedCoverage.INSUFFICIENT
    assert assessment.supporting_refs == ()


def test_inventory_answer_must_match_the_target_deployment() -> None:
    need = _need(ContextNeedKind.OBJECT_IDENTITY, hints=("CE",))
    stale = evaluate_context_need(
        need,
        network_view=_view(),
        ledger=_ledger(),
        inventory=_inventory(config_epoch="cfg-1"),
        context=NeedEvaluationContext(config_epoch="cfg-2"),
    )
    unknown = evaluate_context_need(
        need,
        network_view=_view(),
        ledger=_ledger(),
        inventory=_inventory(config_epoch=None),
        context=NeedEvaluationContext(config_epoch="cfg-2"),
    )

    assert stale.coverage is NeedCoverage.PARTIAL
    assert stale.reason is AssessmentReason.VERSION_MISMATCH
    assert unknown.coverage is NeedCoverage.PARTIAL
    assert unknown.reason is AssessmentReason.VERSION_UNKNOWN


def test_object_identity_still_accepts_an_observed_relation() -> None:
    need = _need(ContextNeedKind.OBJECT_IDENTITY)
    assessment = evaluate_context_need(
        need, network_view=_view(_link()), ledger=_ledger(_evidence())
    )

    assert assessment.coverage is NeedCoverage.SUFFICIENT
    assert assessment.supporting_refs == ("evidence:lldp:1",)


# --------------------------------------------------------------- version gates


def test_stale_anchor_cannot_answer_a_newer_target_version() -> None:
    need = _need(ContextNeedKind.PHYSICAL_ADJACENCY)
    assessment = evaluate_context_need(
        need,
        network_view=_view(_link()),
        ledger=_ledger(_evidence()),
        context=NeedEvaluationContext(config_epoch="cfg-2", state_epoch="state-1"),
    )

    assert assessment.coverage is NeedCoverage.PARTIAL
    assert assessment.reason is AssessmentReason.VERSION_MISMATCH
    assert assessment.supporting_refs == ()


def test_missing_epoch_in_the_anchor_is_not_a_wildcard() -> None:
    need = _need(ContextNeedKind.PHYSICAL_ADJACENCY)
    anchor = VersionAnchor(config_epoch=None, state_epoch="state-1", observed_at=_NOW)
    assessment = evaluate_context_need(
        need,
        network_view=_view(_link(anchor=anchor)),
        ledger=_ledger(_evidence()),
        context=NeedEvaluationContext(config_epoch="cfg-1"),
    )

    assert assessment.coverage is NeedCoverage.PARTIAL
    assert assessment.reason is AssessmentReason.VERSION_UNKNOWN


def test_stale_evidence_does_not_support_a_current_answer() -> None:
    need = _need(ContextNeedKind.PHYSICAL_ADJACENCY)
    assessment = evaluate_context_need(
        need,
        network_view=_view(_link()),
        ledger=_ledger(_evidence(state_epoch="state-9")),
        context=NeedEvaluationContext(config_epoch="cfg-1", state_epoch="state-1"),
    )

    assert assessment.coverage is NeedCoverage.PARTIAL
    assert assessment.supporting_refs == ()


# -------------------------------------------------------------------- commit


def test_sufficient_assessment_resolves_the_need_with_its_evidence() -> None:
    need = _need(ContextNeedKind.PHYSICAL_ADJACENCY)
    context = _context(need)
    assessment = evaluate_context_need(
        need, network_view=_view(_link()), ledger=_ledger(_evidence())
    )

    resolved = resolve_need_if_sufficient(context, assessment)

    assert resolved is not context
    assert resolved.revision == context.revision + 1
    record = resolved.need("need:1")
    assert record is not None
    assert record.status.value == "RESOLVED"
    # 保存的正是评估给出的可信材料，不是关系 ID。
    assert record.resolution_refs == ("evidence:lldp:1",)


def test_assessment_cannot_be_committed_to_another_need() -> None:
    need = _need(ContextNeedKind.PHYSICAL_ADJACENCY)
    other = ContextNeed(
        need_id="need:2",
        case_id=_CASE,
        kind=ContextNeedKind.PROTOCOL_CONTEXT,
        question="Which protocol instance owns this address?",
        purpose="identify the protocol context",
        related_object_hints=("CE", "ISP"),
    )
    context = _context(need, other)
    assessment = evaluate_context_need(
        need, network_view=_view(_link()), ledger=_ledger(_evidence())
    )
    mismatched = ContextNeedAssessment(
        need_id=assessment.need_id,
        kind=other.kind,
        coverage=assessment.coverage,
        reason=assessment.reason,
        supporting_refs=assessment.supporting_refs,
    )

    with pytest.raises(ContractViolation, match="CONTEXT_NEED_ASSESSMENT_MISMATCH"):
        resolve_need_if_sufficient(context, mismatched)


def test_need_and_view_must_belong_to_the_same_case() -> None:
    foreign_link = _link().model_copy(update={"case_id": "case:other"})
    foreign_view = NetworkContextView(
        case_id="case:other", revision=1, relations=(foreign_link,)
    )

    with pytest.raises(ContractViolation, match="CASE_MISMATCH"):
        evaluate_context_need(
            _need(ContextNeedKind.PHYSICAL_ADJACENCY),
            network_view=foreign_view,
            ledger=_ledger(_evidence()),
        )


# ------------------------------------------------- BGP 邻居：存在性 vs 枚举


def _bgp_relation(
    peer: str = "192.0.2.2",
    *,
    device: str = "CE",
    evidence_id: str = "evidence:bgp:1",
    origin: RelationOrigin = RelationOrigin.OBSERVATION_DERIVED,
) -> NetworkRelation:
    return NetworkRelation(
        relation_id=f"relation:bgp:{device}:{peer}",
        case_id=_CASE,
        kind=NetworkRelationKind.LOGICAL,
        relation_type=NetworkRelationType.BGP_PEER_ON_DEVICE,
        source_object=ObjectRef(
            object_type=ObjectType.BGP_PEER,
            identity={"device": device, "vrf": "default", "afi_safi": "ipv4", "peer": peer},
        ),
        target_object=ObjectRef(object_type=ObjectType.DEVICE, identity={"device": device}),
        origin=origin,
        source_refs=(evidence_id,),
        version_anchor=_ANCHOR,
    )


def _bgp_evidence(
    evidence_id: str = "evidence:bgp:1",
    *,
    completeness: CoverageCompleteness = CoverageCompleteness.COMPLETE,
) -> EvidenceRecord:
    return EvidenceRecord(
        evidence_id=evidence_id,
        observation_id="obs:bgp:1",
        case_id=_CASE,
        subject_key='["BGP_PEER","CE","default","ipv4","192.0.2.2"]',
        fact={"peer": "192.0.2.2", "present": True},
        coverage=Coverage(
            domain="CE/default/ipv4/bgp-peer",
            completeness=completeness,
            negative_proof=NegativeProofStatus.OPEN_WORLD,
        ),
        version=_ANCHOR,
        origin=EvidenceOrigin.OBSERVED_STATE,
        parser_version="bgp-peer/1",
    )


def _bgp_lead_need(
    answer_target: NeedAnswerTarget | None = NeedAnswerTarget.BGP_PEER_LEAD,
) -> ContextNeed:
    return ContextNeed(
        need_id="need:bgp",
        case_id=_CASE,
        kind=ContextNeedKind.LOGICAL_RELATION,
        question="Which BGP peers does CE report?",
        purpose="find a peer object to investigate",
        related_object_hints=("CE",),
        related_symptom_indices=(0,),
        answer_target=answer_target,
    )


def test_bgp_peer_lead_accepts_one_entry_from_a_partial_listing() -> None:
    r"""存在性目标：截断回显里已解析出的一条邻居就是可用的线索。"""
    assessment = evaluate_context_need(
        _bgp_lead_need(),
        network_view=_view(_bgp_relation()),
        ledger=_ledger(_bgp_evidence(completeness=CoverageCompleteness.PARTIAL)),
    )

    assert assessment.coverage is NeedCoverage.SUFFICIENT
    assert assessment.supporting_refs == ("evidence:bgp:1",)


def test_the_same_listing_does_not_answer_an_enumeration_need() -> None:
    r"""同一份材料、同一份证据：默认的“有哪些”问法仍要求覆盖完整。"""
    assessment = evaluate_context_need(
        _bgp_lead_need(None),
        network_view=_view(_bgp_relation()),
        ledger=_ledger(_bgp_evidence(completeness=CoverageCompleteness.PARTIAL)),
    )

    assert assessment.coverage is NeedCoverage.PARTIAL
    assert assessment.reason is AssessmentReason.INCOMPLETE_COVERAGE


def test_bgp_peer_lead_is_not_answered_by_another_logical_relation() -> None:
    r"""问的是 BGP 邻居，一条 VRRP 绑定关系再完整也不算回答。"""
    relation = NetworkRelation(
        relation_id="relation:vrrp:1",
        case_id=_CASE,
        kind=NetworkRelationKind.LOGICAL,
        relation_type=NetworkRelationType.VRRP_INSTANCE_ON_INTERFACE,
        source_object=_CE_VRRP,
        target_object=_CE_ETH1,
        origin=RelationOrigin.OBSERVATION_DERIVED,
        source_refs=("evidence:vrrp:1",),
        version_anchor=_ANCHOR,
    )
    evidence = EvidenceRecord(
        evidence_id="evidence:vrrp:1",
        observation_id="obs:vrrp:1",
        case_id=_CASE,
        subject_key='["VRRP_INSTANCE","CE","Vlanif120","42","ipv4"]',
        fact={"state": "master"},
        coverage=Coverage(
            domain="CE/Vlanif120/vrrp",
            completeness=CoverageCompleteness.COMPLETE,
            negative_proof=NegativeProofStatus.OPEN_WORLD,
        ),
        version=_ANCHOR,
        origin=EvidenceOrigin.OBSERVED_STATE,
        parser_version="vrrp/1",
    )

    assessment = evaluate_context_need(
        _bgp_lead_need(), network_view=_view(relation), ledger=_ledger(evidence)
    )

    assert assessment.coverage is NeedCoverage.PARTIAL
    assert assessment.reason is AssessmentReason.CONTEXT_NOT_DECISIVE
    assert assessment.supporting_refs == ()


def test_an_empty_listing_is_not_a_negative_proof_for_a_peer_lead() -> None:
    r"""空回显只说明本次没列出邻居，不能据此断言“没有邻居”。"""
    assessment = evaluate_context_need(
        _bgp_lead_need(), network_view=_view(), ledger=_ledger()
    )

    assert assessment.coverage is NeedCoverage.INSUFFICIENT
    assert assessment.reason is AssessmentReason.NO_RELEVANT_CONTEXT
    assert not assessment.sufficient


def test_bgp_peer_lead_still_requires_state_bearing_provenance() -> None:
    r"""报告里说“有个邻居”不算取证：来源不合格时仍停在 PARTIAL。"""
    assessment = evaluate_context_need(
        _bgp_lead_need(),
        network_view=_view(_bgp_relation(origin=RelationOrigin.USER_REPORTED)),
        ledger=_ledger(_bgp_evidence()),
    )

    assert assessment.coverage is NeedCoverage.PARTIAL
    assert assessment.reason is AssessmentReason.SOURCE_NOT_EVIDENCE
